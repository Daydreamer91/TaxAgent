"""上传发票解析与校验（演示：支持 JSON / CSV 结构化发票文件）。

诚实标注：
- 不解析 PDF / OFD / 图片版式发票（那需要 OCR 或版式解析服务），仅接受结构化 JSON / CSV；
  生产可在 `parse_invoice_file()` 处增加电子发票 OFD/XML 解析或 OCR 适配器，下游校验与入库逻辑不变。
- 金额一致性校验：|税额 - 不含税金额 × 税率| ≤ 0.02 元。
"""
from __future__ import annotations

import csv
import io
import json
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from app.domain.tax_engine import RECHECK_ENTERTAINMENT, compute_surtax, compute_vat, f2

SUPPORTED_EXTENSIONS = (".json", ".csv")
MAX_INVOICES_PER_UPLOAD = 1000
TAX_TOLERANCE = Decimal("0.02")

DIRECTION_ALIASES = {
    "output": "output", "销项": "output", "销项税额": "output", "销项发票": "output", "sales": "output", "out": "output", "s": "output",
    "input": "input", "进项": "input", "进项税额": "input", "进项发票": "input", "purchase": "input", "in": "input", "p": "input",
}

CATEGORY_ALIASES = {
    "goods": "goods", "货物": "goods", "商品": "goods", "货物销售": "goods", "销售货物": "goods", "材料": "goods", "设备": "goods",
    "services": "services", "服务": "services", "劳务": "services", "服务费": "services", "技术服务": "services", "软件服务": "services",
    "entertainment": "entertainment", "业务招待": "entertainment", "业务招待费": "entertainment", "餐饮": "entertainment",
    "招待": "entertainment", "娱乐": "entertainment", "交际应酬": "entertainment",
    "property": "property", "不动产": "property", "固定资产": "property",
    "intangible": "intangible", "无形资产": "intangible",
    "other": "other", "其他": "other",
}

FIELD_ALIASES = {
    "invoice_no": ("发票号码", "发票号", "数电票号码", "发票编号", "invoice_no", "invoice_number", "invoiceNumber", "number", "no", "id"),
    "invoice_type": ("发票类型", "票种", "发票种类", "invoice_type", "type"),
    "invoice_date": ("开票日期", "日期", "invoice_date", "issue_date", "date"),
    "direction": ("进销项", "方向", "发票方向", "进销项类型", "direction", "kind"),
    "buyer": ("购买方", "购方名称", "购买方名称", "购方", "buyer", "buyer_name"),
    "buyer_tax_id": ("购买方纳税人识别号", "购方税号", "购买方税号", "购方纳税人识别号", "buyer_tax_id", "buyer_taxpayer_id", "buyer_tin"),
    "seller": ("销售方", "销方名称", "销售方名称", "销方", "seller", "seller_name"),
    "seller_tax_id": ("销售方纳税人识别号", "销方税号", "销售方税号", "销方纳税人识别号", "seller_tax_id", "seller_taxpayer_id", "seller_tin"),
    "item": ("项目名称", "货物或应税劳务名称", "货物或应税劳务、服务名称", "商品名称", "项目", "item", "goods", "project", "description"),
    "category": ("分类", "类别", "费用类别", "category"),
    "amount": ("不含税金额", "金额", "不含税价", "不含税销售额", "amount", "amount_excl_tax", "net_amount"),
    "rate": ("税率", "征收率", "rate", "tax_rate"),
    "tax": ("税额", "tax_amount", "tax"),
    "deductible": ("是否可抵扣", "可抵扣", "deductible"),
}


class UnsupportedInvoiceFormat(ValueError):
    """文件类型不支持（如 PDF/OFD/图片）。"""


class InvoiceParseError(ValueError):
    """文件无法解析（编码、JSON/CSV 语法、结构不对）。"""


class InvoiceValidationError(ValueError):
    """发票字段校验失败（缺字段、金额不一致、购销方不是当前企业等）。"""


def _pick(raw: dict[str, Any], *aliases: str) -> Any:
    if not isinstance(raw, dict):
        return None
    lowered = {str(k).strip().lower(): v for k, v in raw.items()}
    for alias in aliases:
        key = alias.lower()
        if key in lowered and lowered[key] not in (None, ""):
            return lowered[key]
        if alias in raw and raw[alias] not in (None, ""):
            return raw[alias]
    return None


def _get_field(raw: dict[str, Any], field: str) -> Any:
    return _pick(raw, *FIELD_ALIASES[field])


def _to_decimal(value: Any, label: str) -> Decimal:
    if isinstance(value, bool) or value is None or value == "":
        raise InvoiceValidationError(f"{label}缺失")
    text = str(value).strip().replace(",", "").replace("，", "").replace("¥", "").replace("￥", "").replace(" ", "")
    if text.endswith("元"):
        text = text[:-1]
    try:
        return Decimal(text)
    except Exception as exc:  # noqa: BLE001
        raise InvoiceValidationError(f"{label}格式不正确：{value!r}") from exc


def _parse_rate(value: Any) -> Decimal:
    if value is None or value == "":
        raise InvoiceValidationError("税率（rate / 税率）缺失")
    text = str(value).strip().replace(" ", "")
    if text.endswith("%"):
        rate = Decimal(text[:-1]) / Decimal("100")
    else:
        rate = _to_decimal(text, "税率")
        if rate > 1:
            rate = rate / Decimal("100")
    if rate < 0 or rate > 1:
        raise InvoiceValidationError(f"税率超出合理范围：{value!r}（应在 0%~100% 之间）")
    return rate


def _parse_bool(value: Any, default: bool = True) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("是", "可抵扣", "true", "1", "yes", "y", "可以"):
        return True
    if text in ("否", "不可抵扣", "false", "0", "no", "n", "不可以"):
        return False
    raise InvoiceValidationError(f"“是否可抵扣”取值无法识别：{value!r}（请填 是/否）")


def _parse_date(value: Any) -> str:
    if value is None or value == "":
        return ""
    text = str(value).strip().replace("/", "-").replace(".", "-")
    if len(text) == 8 and text.isdigit():
        text = f"{text[:4]}-{text[4:6]}-{text[6:]}"
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date().isoformat()
    except ValueError as exc:
        raise InvoiceValidationError(f"开票日期格式不正确：{value!r}（应为 YYYY-MM-DD）") from exc


def _infer_category(raw_category: Any, text: str) -> str:
    if raw_category not in (None, ""):
        key = str(raw_category).strip()
        mapped = CATEGORY_ALIASES.get(key) or CATEGORY_ALIASES.get(key.lower())
        if mapped:
            return mapped
        for token, cat in CATEGORY_ALIASES.items():
            if token and token in key:
                return cat
        return "other"
    probe = text or ""
    if any(k in probe for k in ("餐饮", "招待", "宴请", "娱乐", "交际应酬", "KTV", "酒水")):
        return "entertainment"
    if any(k in probe for k in ("服务", "咨询", "租赁", "软件", "技术", "运输", "配送", "物业", "维修", "广告", "设计")):
        return "services"
    if any(k in probe for k in ("货物", "商品", "设备", "材料", "办公用品", "食品", "日用品", "批发")):
        return "goods"
    return "other"


def _parse_direction_value(value: Any, idx: int | None = None) -> str:
    token = str(value).strip()
    explicit = DIRECTION_ALIASES.get(token) or DIRECTION_ALIASES.get(token.lower())
    if not explicit and ("销" in token):
        explicit = "output"
    if not explicit and ("进" in token):
        explicit = "input"
    if not explicit:
        where = f"第 {idx} 张发票的" if idx is not None else ""
        raise InvoiceValidationError(
            f"{where}进销项方向无法识别：{value!r}（请填 销项/进项 或 output/input）"
        )
    return explicit


def _resolve_direction(
    raw: dict[str, Any],
    enterprise: dict[str, Any] | None,
    idx: int,
    *,
    default_direction: str | None = None,
) -> str:
    """判断单张发票是销项还是进项。

    优先级：发票自带 direction → 与指定主体（企业/本企业税号或名称）匹配 → 批次默认方向。
    独立测算时可以不传 enterprise；若也没有主体信息，则每张发票必须自带 direction 或使用默认方向。
    """
    ent = enterprise or {}
    ent_tax = str(ent.get("taxpayer_id") or "").strip().upper()
    ent_name = str(ent.get("name") or "").strip()
    ent_label = "当前企业" if enterprise else "当前主体"
    ent_desc = f"{ent_name or '未提供名称'} / {ent_tax or '未提供税号'}"
    buyer = str(_get_field(raw, "buyer") or "").strip()
    seller = str(_get_field(raw, "seller") or "").strip()
    buyer_tax = str(_get_field(raw, "buyer_tax_id") or "").strip().upper()
    seller_tax = str(_get_field(raw, "seller_tax_id") or "").strip().upper()

    inferred: str | None = None
    if seller_tax and ent_tax and seller_tax == ent_tax:
        inferred = "output"
    elif buyer_tax and ent_tax and buyer_tax == ent_tax:
        inferred = "input"
    elif seller and ent_name and seller == ent_name:
        inferred = "output"
    elif buyer and ent_name and buyer == ent_name:
        inferred = "input"

    if buyer_tax and seller_tax and ent_tax and buyer_tax != ent_tax and seller_tax != ent_tax:
        raise InvoiceValidationError(
            f"第 {idx} 张发票的购销方纳税人识别号（购方 {buyer_tax} / 销方 {seller_tax}）均不是{ent_label} {ent_desc}"
        )

    explicit_raw = _get_field(raw, "direction")
    explicit = _parse_direction_value(explicit_raw, idx) if explicit_raw not in (None, "") else None
    if explicit:
        if inferred and inferred != explicit:
            raise InvoiceValidationError(
                f"第 {idx} 张发票的购销方信息指向「{'销项' if inferred == 'output' else '进项'}」，"
                f"但 direction 填的是「{'销项' if explicit == 'output' else '进项'}」，两者矛盾"
            )
        if explicit == "output" and seller_tax and ent_tax and seller_tax != ent_tax:
            raise InvoiceValidationError(f"第 {idx} 张发票标记为销项，但销售方税号 {seller_tax} 不是当前企业 {ent_tax}")
        if explicit == "input" and buyer_tax and ent_tax and buyer_tax != ent_tax:
            raise InvoiceValidationError(f"第 {idx} 张发票标记为进项，但购买方税号 {buyer_tax} 不是当前企业 {ent_tax}")
        return explicit
    if inferred:
        return inferred
    if default_direction:
        return default_direction
    raise InvoiceValidationError(
        f"第 {idx} 张发票无法判断是销项还是进项：请填写 direction（销项/进项），"
        f"或填写购买方/销售方名称或纳税人识别号（当前主体：{ent_desc}）；"
        "独立测算还可在表单中填写本企业税号/名称，或选择“全部按销项/全部按进项”"
    )


def normalize_invoice(
    raw: dict[str, Any],
    enterprise: dict[str, Any] | None = None,
    idx: int = 1,
    *,
    default_direction: str | None = None,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise InvoiceValidationError(f"第 {idx} 张发票不是对象结构")
    try:
        invoice_no = str(_get_field(raw, "invoice_no") or "").strip()
        if not invoice_no:
            raise InvoiceValidationError("缺少发票号码（invoice_no / 发票号码）")
        direction = _resolve_direction(raw, enterprise, idx, default_direction=default_direction)
        amount = _to_decimal(_get_field(raw, "amount"), "不含税金额（amount / 不含税金额）")
        tax = _to_decimal(_get_field(raw, "tax"), "税额（tax / 税额）")
        if amount < 0:
            raise InvoiceValidationError(f"不含税金额不能为负数：{amount}")
        if tax < 0:
            raise InvoiceValidationError(f"税额不能为负数：{tax}")
        if amount == 0 and tax == 0:
            raise InvoiceValidationError("不含税金额与税额同时为 0，无法入账")
        rate = _parse_rate(_get_field(raw, "rate"))
        expected = (amount * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if abs(expected - tax) > TAX_TOLERANCE:
            raise InvoiceValidationError(
                f"发票 {invoice_no} 的税额 {tax} 与 不含税金额×税率 计算值 {expected}（{amount}×{rate}）不一致"
            )
        invoice_date = _parse_date(_get_field(raw, "invoice_date"))
        item = str(_get_field(raw, "item") or "").strip()
        category = _infer_category(_get_field(raw, "category"), item)
        buyer = str(_get_field(raw, "buyer") or "").strip()
        seller = str(_get_field(raw, "seller") or "").strip()
        counterparty = (buyer if direction == "output" else seller) or ("未注明购买方" if direction == "output" else "未注明销售方")
        invoice_type = str(_get_field(raw, "invoice_type") or "").strip() or ("增值税专用发票" if direction == "input" else "增值税普通发票")
        deductible = True if direction == "output" else _parse_bool(_get_field(raw, "deductible"), default=True)
    except InvoiceValidationError as exc:
        msg = str(exc)
        if not msg.startswith(f"第 {idx} 张发票") and not msg.startswith("发票 "):
            msg = f"第 {idx} 张发票：{msg}"
        raise InvoiceValidationError(msg) from exc
    return {
        "invoice_no": invoice_no,
        "direction": direction,
        "invoice_type": invoice_type,
        "invoice_date": invoice_date,
        "counterparty": counterparty,
        "buyer": buyer,
        "seller": seller,
        "item": item,
        "category": category,
        "amount": float(amount),
        "rate": float(rate),
        "tax": float(tax),
        "deductible": deductible,
        "raw": {k: raw[k] for k in list(raw.keys())[:40]},
    }


def _detect_batch_subject(items: list[Any]) -> dict[str, Any] | None:
    """独立测算时，从一批发票中寻找同时出现在购买方和销售方的主体。

    只有当这样的主体（税号优先，其次名称）唯一时才自动识别；否则不猜，交由发票自带的
    direction、用户填写的本企业信息或“全部按销项/进项”决定，避免把方向算反。
    """
    tax_sides: dict[str, set[str]] = {}
    tax_names: dict[str, str] = {}
    name_sides: dict[str, set[str]] = {}
    for raw in items:
        if not isinstance(raw, dict):
            continue
        buyer = str(_get_field(raw, "buyer") or "").strip()
        seller = str(_get_field(raw, "seller") or "").strip()
        buyer_tax = str(_get_field(raw, "buyer_tax_id") or "").strip().upper()
        seller_tax = str(_get_field(raw, "seller_tax_id") or "").strip().upper()
        if buyer_tax:
            tax_sides.setdefault(buyer_tax, set()).add("buyer")
            if buyer:
                tax_names.setdefault(buyer_tax, buyer)
        if seller_tax:
            tax_sides.setdefault(seller_tax, set()).add("seller")
            if seller:
                tax_names.setdefault(seller_tax, seller)
        if buyer:
            name_sides.setdefault(buyer, set()).add("buyer")
        if seller:
            name_sides.setdefault(seller, set()).add("seller")

    dual_tax = [tid for tid, sides in tax_sides.items() if sides == {"buyer", "seller"}]
    if len(dual_tax) == 1:
        tax_id = dual_tax[0]
        return {"taxpayer_id": tax_id, "name": tax_names.get(tax_id, ""), "match_field": "tax_id"}
    if len(dual_tax) > 1:
        return None
    dual_names = [name for name, sides in name_sides.items() if sides == {"buyer", "seller"}]
    if len(dual_names) == 1:
        return {"taxpayer_id": "", "name": dual_names[0], "match_field": "name"}
    return None


def _select_invoice_subject(
    items: list[Any],
    enterprise: dict[str, Any] | None,
    *,
    self_tax_id: str | None = None,
    self_name: str | None = None,
    default_direction: str | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    if enterprise:
        return enterprise, {
            "mode": "enterprise",
            "taxpayer_id": str(enterprise.get("taxpayer_id") or "").strip(),
            "name": str(enterprise.get("name") or "").strip(),
        }
    provided_tax = str(self_tax_id or "").strip()
    provided_name = str(self_name or "").strip()
    if provided_tax or provided_name:
        return {"taxpayer_id": provided_tax, "name": provided_name}, {
            "mode": "provided",
            "taxpayer_id": provided_tax,
            "name": provided_name,
        }
    if default_direction:
        return None, {
            "mode": "default_direction",
            "default_direction": default_direction,
            "taxpayer_id": "",
            "name": "",
        }
    detected = _detect_batch_subject(items)
    if detected:
        return detected, {
            "mode": "auto_detected",
            "taxpayer_id": detected.get("taxpayer_id", ""),
            "name": detected.get("name", ""),
            "match_field": detected.get("match_field"),
        }
    return None, {"mode": "invoice_direction", "taxpayer_id": "", "name": ""}


def normalize_invoices_with_meta(
    items: list[Any],
    enterprise: dict[str, Any] | None = None,
    *,
    self_tax_id: str | None = None,
    self_name: str | None = None,
    default_direction: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """规范化整批发票，并返回本次采用的主体判定方式（独立测算界面展示用）。"""
    if not isinstance(items, list) or not items:
        raise InvoiceParseError("文件中没有可导入的发票记录")
    if len(items) > MAX_INVOICES_PER_UPLOAD:
        raise InvoiceParseError(f"单次上传最多 {MAX_INVOICES_PER_UPLOAD} 张发票，当前 {len(items)} 张")
    default_dir = _parse_direction_value(default_direction) if default_direction not in (None, "") else None
    subject, identity = _select_invoice_subject(
        items,
        enterprise,
        self_tax_id=self_tax_id,
        self_name=self_name,
        default_direction=default_dir,
    )
    invoices = [
        normalize_invoice(item, subject, i, default_direction=default_dir)
        for i, item in enumerate(items, 1)
    ]
    return invoices, identity


def normalize_invoices(
    items: list[Any],
    enterprise: dict[str, Any] | None = None,
    *,
    self_tax_id: str | None = None,
    self_name: str | None = None,
    default_direction: str | None = None,
) -> list[dict[str, Any]]:
    invoices, _ = normalize_invoices_with_meta(
        items,
        enterprise,
        self_tax_id=self_tax_id,
        self_name=self_name,
        default_direction=default_direction,
    )
    return invoices


def calculate_standalone_invoices(
    invoices: list[dict[str, Any]],
    *,
    small_low_profit: bool = False,
) -> dict[str, Any]:
    """不绑定企业的独立发票测算。

    口径：
    - 增值税只根据发票：销项税额、可抵扣进项税额（业务招待类按规则作进项转出）。
    - 未提供营业收入，不计算增值税税负率；未提供上期留抵，按 0 计。
    - 附加税费按应纳增值税 × 12%，可选小型微利减半（× 6%）。
    - 企业所得税需利润表、成本费用及优惠资格，仅凭发票无法完整计算，明确返回不可计算。
    """
    output_rows = [r for r in invoices if r.get("direction") == "output"]
    input_rows = [r for r in invoices if r.get("direction") == "input"]
    invoice_data = {"output_invoices": output_rows, "input_invoices": input_rows}
    vat = compute_vat(
        invoice_data,
        revenue=0,
        prior_credit=0,
        recheck_flags=(RECHECK_ENTERTAINMENT,),
    )
    vat["vat_burden"] = None
    vat["note"] = "未提供营业收入，不计算增值税税负率；业务招待类可抵扣进项已按规则自动转出。"

    surtax_standard = compute_surtax(vat["vat_payable"], False)
    surtax_reduced = compute_surtax(vat["vat_payable"], True)
    surtax_applied = surtax_reduced if small_low_profit else surtax_standard

    vat_payable = Decimal(str(vat["vat_payable"]))
    total_tax_payable = f2(vat_payable + Decimal(str(surtax_applied["total"])))
    total_if_reduced = f2(vat_payable + Decimal(str(surtax_reduced["total"])))
    input_tax_all = sum((Decimal(str(r.get("tax", 0))) for r in input_rows), Decimal("0"))
    input_amount_all = sum((Decimal(str(r.get("amount", 0))) for r in input_rows), Decimal("0"))
    vat["input_amount_total"] = f2(input_amount_all)

    summary = {
        "invoice_count": len(invoices),
        "output_count": len(output_rows),
        "input_count": len(input_rows),
        "output_amount_total": vat["output_amount_total"],
        "output_tax_total": vat["output_tax_total"],
        "input_amount_total": vat["input_amount_total"],
        "input_tax_total": f2(input_tax_all),
        "input_tax_claimed": vat["input_tax_claimed"],
        "entertainment_input_tax": vat["potential_transfer_out"],
        "input_transfer_out": vat["transfer_out"],
        "input_tax_deductible": vat["input_tax_deductible"],
        "vat_payable": vat["vat_payable"],
        "carryforward_to_next": vat["carryforward_to_next"],
        "surtax_total": surtax_applied["total"],
        "surtax_standard_total": surtax_standard["total"],
        "surtax_reduced_total": surtax_reduced["total"],
        "small_low_profit_applied": small_low_profit,
        "total_tax_payable": total_tax_payable,
        "total_tax_payable_if_small_low_profit": total_if_reduced,
        "cit_payable": None,
    }
    return {
        "summary": summary,
        "vat": vat,
        "surtax": {
            "applied": surtax_applied,
            "standard": surtax_standard,
            "reduced_small_low_profit": surtax_reduced,
            "small_low_profit_applied": small_low_profit,
        },
        "cit": {
            "calculable": False,
            "payable": None,
            "reason": "企业所得税需结合利润表（营业收入、成本、费用）、纳税调整及小型微利资格计算，仅凭发票无法完整测算。",
        },
        "assumptions": [
            "本结果仅基于本次上传的发票，不绑定预设企业，也不写入企业申报数据。",
            "销项税额、可抵扣进项税额、业务招待类进项转出及应纳增值税按发票明细计算。",
            "不可抵扣进项（是否可抵扣=否）不参与抵扣；业务招待类可抵扣进项按规则自动转出。",
            "未提供上期留抵税额，按 0 计算；未提供营业收入，不计算增值税税负率。",
            "附加税费 = 应纳增值税 ×（城建税 7% + 教育费附加 3% + 地方教育附加 2%）；小型微利减半时按 6%。",
            "企业所得税无法仅凭发票计算，本结果不含企业所得税。",
        ],
    }


def _decode_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    raise InvoiceParseError("文件编码无法识别，请使用 UTF-8 或 GBK 编码")


def parse_invoice_file(filename: str, raw: bytes) -> list[dict[str, Any]]:
    """解析上传文件，返回原始发票 dict 列表（未做业务校验）。"""
    ext = Path(filename or "").suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        raise UnsupportedInvoiceFormat(
            f"不支持的文件类型 {ext or '（无扩展名）'}：当前接口接受结构化 JSON（.json）或 CSV（.csv）发票明细；"
            "PDF / OFD / 图片版式发票需要 OCR 或版式解析服务，演示环境未接入"
        )
    if not raw or not raw.strip():
        raise InvoiceParseError("上传文件为空")
    text = _decode_bytes(raw)

    if ext == ".json":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise InvoiceParseError(f"JSON 解析失败：第 {exc.lineno} 行第 {exc.colno} 列，{exc.msg}") from exc
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for key in ("invoices", "items", "data", "records", "发票"):
                if isinstance(data.get(key), list):
                    return data[key]
            if any(_get_field(data, f) not in (None, "") for f in ("invoice_no", "amount")):
                return [data]
        raise InvoiceParseError("JSON 结构无法识别：请提供发票数组、{\"invoices\": [...]} 或单张发票对象")

    # CSV
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise InvoiceParseError("CSV 缺少表头行")
    rows: list[dict[str, Any]] = []
    for line_no, row in enumerate(reader, 2):
        cleaned = {(k or "").strip(): (v.strip() if isinstance(v, str) else v) for k, v in row.items() if k is not None}
        if not any(str(v or "").strip() for v in cleaned.values()):
            continue  # 跳过空行
        cleaned["__row__"] = line_no
        rows.append(cleaned)
    if not rows:
        raise InvoiceParseError("CSV 中没有数据行（只有表头或全部为空行）")
    return rows


def summarize_uploaded(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """上传发票汇总（口径与算税引擎一致：进项税额只统计可抵扣的）。"""
    def r2(value: Decimal) -> float:
        return float(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

    outputs = [r for r in rows if r.get("direction") == "output"]
    inputs = [r for r in rows if r.get("direction") == "input"]
    output_amount = sum((Decimal(str(r["amount"])) for r in outputs), Decimal("0"))
    output_tax = sum((Decimal(str(r["tax"])) for r in outputs), Decimal("0"))
    input_amount = sum((Decimal(str(r["amount"])) for r in inputs), Decimal("0"))
    input_tax_claimed = sum((Decimal(str(r["tax"])) for r in inputs if r.get("deductible", True)), Decimal("0"))
    input_tax_all = sum((Decimal(str(r["tax"])) for r in inputs), Decimal("0"))
    entertainment_tax = sum(
        (Decimal(str(r["tax"])) for r in inputs if r.get("deductible", True) and r.get("category") == "entertainment"),
        Decimal("0"),
    )
    return {
        "invoice_count": len(rows),
        "output_count": len(outputs),
        "input_count": len(inputs),
        "output_amount_total": r2(output_amount),
        "output_tax_total": r2(output_tax),
        "input_amount_total": r2(input_amount),
        "input_tax_claimed": r2(input_tax_claimed),
        "input_tax_total": r2(input_tax_all),
        "entertainment_input_tax": r2(entertainment_tax),
    }
