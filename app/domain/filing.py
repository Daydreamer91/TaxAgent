"""申报表草稿生成与表间勾稽校验（纯确定性逻辑，演示口径）。"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from app.domain.tax_engine import D, f2, invoice_totals
from app.utils import canonical_json, sha256_hex

DISCLAIMER = "演示申报表草稿：非真实电子税务局申报表，未经过税局校验，不构成申报或涉税意见。"


def build_vat_return(enterprise: dict[str, Any], period: str, vat: dict[str, Any], surtax: dict[str, Any]) -> dict[str, Any]:
    rows = [
        {"line": "1", "item": "按适用税率计税销售额（不含税）", "amount": vat["output_amount_total"]},
        {"line": "2", "item": "销项税额", "amount": vat["output_tax_total"]},
        {"line": "3", "item": "进项税额（已抵扣）", "amount": vat["input_tax_claimed"]},
        {"line": "4", "item": "进项税额转出", "amount": vat["transfer_out"]},
        {"line": "5", "item": "上期留抵税额", "amount": vat["prior_vat_credit"]},
        {"line": "6", "item": "应纳税额", "amount": vat["vat_payable"]},
        {"line": "7", "item": "期末留抵税额", "amount": vat["carryforward_to_next"]},
        {"line": "8", "item": "城市维护建设税（减半后）", "amount": surtax["items"][0]["actual"]},
        {"line": "9", "item": "教育费附加（减半后）", "amount": surtax["items"][1]["actual"]},
        {"line": "10", "item": "地方教育附加（减半后）", "amount": surtax["items"][2]["actual"]},
        {"line": "11", "item": "附加税费合计", "amount": surtax["total"]},
    ]
    return {
        "form_code": "增值税及附加税费申报表（一般纳税人适用·演示简表）",
        "taxpayer_name": enterprise["name"],
        "taxpayer_id": enterprise["taxpayer_id"],
        "period": period,
        "rows": rows,
        "taxable_sales": vat["output_amount_total"],
        "output_tax": vat["output_tax_total"],
        "input_tax_claimed": vat["input_tax_claimed"],
        "transfer_out": vat["transfer_out"],
        "vat_payable": vat["vat_payable"],
        "surtax_total": surtax["total"],
        "vat_burden": vat["vat_burden"],
        "declaration": DISCLAIMER,
    }


def build_cit_return(enterprise: dict[str, Any], period: str, cit: dict[str, Any]) -> dict[str, Any]:
    rows = [
        {"line": "1", "item": "营业收入", "amount": cit["revenue"]},
        {"line": "2", "item": "营业成本", "amount": cit["cost"]},
        {"line": "3", "item": "期间费用", "amount": cit["expenses_total"]},
        {"line": "4", "item": "利润总额（已扣除税金及附加）", "amount": cit["accounting_profit"]},
        {"line": "5", "item": "纳税调整增加额", "amount": cit["total_increase_adjustment"]},
        {"line": "5.1", "item": "其中：业务招待费纳税调增", "amount": cit["entertainment_add_back"]},
        {"line": "5.2", "item": "其中：罚款、罚金等纳税调增", "amount": cit["fines_add_back"]},
        {"line": "6", "item": "应纳税所得额", "amount": cit["taxable_income"]},
        {"line": "7", "item": "应纳所得税额（法定税率25%）", "amount": cit["statutory_tax"]},
        {"line": "8", "item": "减免所得税额（小型微利优惠）", "amount": cit["tax_reduction"]},
        {"line": "9", "item": "实际应纳所得税额", "amount": cit["cit_payable"]},
        {"line": "10", "item": "本期应补（退）所得税额", "amount": cit["cit_payable"]},
    ]
    return {
        "form_code": "企业所得税月（季）度预缴纳税申报表（A类·演示简表）",
        "taxpayer_name": enterprise["name"],
        "taxpayer_id": enterprise["taxpayer_id"],
        "period": period,
        "rows": rows,
        "revenue": cit["revenue"],
        "cost": cit["cost"],
        "expenses_total": cit["expenses_total"],
        "profit_total": cit["accounting_profit"],
        "total_increase_adjustment": cit["total_increase_adjustment"],
        "taxable_income": cit["taxable_income"],
        "statutory_tax": cit["statutory_tax"],
        "tax_reduction": cit["tax_reduction"],
        "cit_payable": cit["cit_payable"],
        "qualified_small_low_profit": cit["qualified_small_low_profit"],
        "effective_rate": cit["effective_rate"],
        "declaration": DISCLAIMER,
    }


def _check(check_id: str, name: str, left: Any, right: Any, tolerance: float = 0.01) -> dict[str, Any]:
    lv, rv = D(left), D(right)
    diff = lv - rv
    passed = abs(diff) <= D(tolerance)
    return {
        "id": check_id,
        "name": name,
        "left": f2(lv),
        "right": f2(rv),
        "diff": f2(diff),
        "status": "pass" if passed else "fail",
    }


def run_reconciliation(
    erp: dict[str, Any],
    invoice_data: dict[str, Any],
    vat: dict[str, Any],
    surtax: dict[str, Any],
    cit: dict[str, Any],
    vat_return: dict[str, Any],
    cit_return: dict[str, Any],
) -> dict[str, Any]:
    totals = invoice_totals(invoice_data)
    expected_surtax = D(vat["vat_payable"]) * D("0.12") * (D("0.5") if surtax["reduced"] else D("1"))
    expected_cit = D(cit["taxable_income"]) * (D("0.05") if cit["qualified_small_low_profit"] else D("0.25"))
    profit_expected = D(erp["revenue"]) - D(erp["cost"]) - D(erp["expenses_total"]) - D(surtax["total"])
    taxable_expected = D(cit_return["profit_total"]) + D(cit["total_increase_adjustment"])
    vat_expected = max(D(0), D(vat["output_tax_total"]) - D(vat["input_tax_deductible"]) - D(vat["prior_vat_credit"]))

    checks = [
        _check("REC-01", "增值税申报销售额 = 销项发票不含税合计", vat_return["taxable_sales"], totals["output_amount_total"]),
        _check("REC-02", "企业所得税营业收入 = 增值税申报销售额", cit_return["revenue"], vat_return["taxable_sales"]),
        _check("REC-03", "利润总额 = 收入 - 成本 - 期间费用 - 税金及附加", cit_return["profit_total"], profit_expected),
        _check("REC-04", "销项税额 = 销项发票税额合计", vat_return["output_tax"], totals["output_tax_total"]),
        _check("REC-05", "增值税应纳税额 = 销项 - 可抵扣进项 - 上期留抵", vat["vat_payable"], vat_expected),
        _check("REC-06", "附加税费 = 应纳增值税 × 12% × 减征比例", surtax["total"], expected_surtax),
        _check("REC-07", "应纳税所得额 = 利润总额 + 纳税调整增加额", cit["taxable_income"], taxable_expected),
        _check("REC-08", "实际应纳所得税额 = 应纳税所得额 × 实际适用税负", cit["cit_payable"], expected_cit),
    ]
    failed = [c for c in checks if c["status"] == "fail"]
    return {
        "checks": checks,
        "total": len(checks),
        "passed": len(checks) - len(failed),
        "failed": len(failed),
        "all_passed": not failed,
        "failed_ids": [c["id"] for c in failed],
    }


def build_filing_package(
    enterprise: dict[str, Any],
    period: str,
    vat_return: dict[str, Any],
    cit_return: dict[str, Any],
    reconciliation: dict[str, Any],
    calc_round: int,
    generated_at: str,
) -> dict[str, Any]:
    payload = {
        "enterprise_id": enterprise["id"],
        "taxpayer_id": enterprise["taxpayer_id"],
        "period": period,
        "round": calc_round,
        "vat_return": vat_return,
        "cit_return": cit_return,
        "reconciliation": reconciliation,
    }
    checksum = sha256_hex(canonical_json(payload))[:16]
    return {
        "package_id": f"PKG-{period.replace('Q', '-Q')}-{checksum[:8].upper()}",
        "checksum": checksum,
        "version": 1,
        "enterprise_id": enterprise["id"],
        "enterprise_name": enterprise["name"],
        "taxpayer_id": enterprise["taxpayer_id"],
        "period": period,
        "round": calc_round,
        "forms": {"vat_return": vat_return, "cit_return": cit_return},
        "reconciliation": reconciliation,
        "generated_at": generated_at,
        "disclaimer": DISCLAIMER,
    }
