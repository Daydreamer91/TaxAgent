"""确定性算税引擎（纯 Python，无大模型参与数学计算）。

演示口径说明：
- 金额以 Decimal 计算，四舍五入保留 2 位小数（ROUND_HALF_UP）。
- 企业所得税按“单季简化口径”测算，未考虑以前期间累计损益、弥补亏损、研发加计扣除等事项。
- 所有规则参数来自 Agent Skill 规则包（skills/*/rules.json），演示中为了可测试性在代码里保留同口径默认值。
"""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Iterable

RECHECK_ENTERTAINMENT = "entertainment_transfer_out"

NON_DEDUCTIBLE_CATEGORIES = {"entertainment", "personal_consumption", "collective_welfare"}
TRANSFER_OUT_CATEGORIES = {"entertainment"}


def D(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if value is None:
        return Decimal("0")
    return Decimal(str(value))


def q2(value: Any) -> Decimal:
    return D(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def f2(value: Any) -> float:
    return float(q2(value))


def _invoice_totals(invoice_data: dict[str, Any]) -> dict[str, Any]:
    """兼容明细发票与关键字兜底摘要两种数据形态。"""
    outputs = invoice_data.get("output_invoices")
    inputs = invoice_data.get("input_invoices")
    if outputs is not None and inputs is not None:
        output_tax = sum((D(i.get("tax")) for i in outputs), Decimal("0"))
        output_amount = sum((D(i.get("amount")) for i in outputs), Decimal("0"))
        input_tax_claimed = sum((D(i.get("tax")) for i in inputs if i.get("deductible", True)), Decimal("0"))
        input_amount = sum((D(i.get("amount")) for i in inputs), Decimal("0"))
        potential_transfer = sum(
            (D(i.get("tax")) for i in inputs if i.get("deductible", True) and i.get("category") in TRANSFER_OUT_CATEGORIES),
            Decimal("0"),
        )
        transfer_items = [
            {
                "id": i.get("id"),
                "seller": i.get("seller"),
                "item": i.get("item"),
                "category": i.get("category"),
                "tax": f2(i.get("tax")),
            }
            for i in inputs
            if i.get("deductible", True) and i.get("category") in TRANSFER_OUT_CATEGORIES
        ]
        invoice_count = len(outputs) + len(inputs)
    else:
        output_tax = D(invoice_data.get("output_tax_total"))
        output_amount = D(invoice_data.get("output_amount_total"))
        input_tax_claimed = D(invoice_data.get("input_tax_total"))
        input_amount = D(invoice_data.get("input_amount_total"))
        potential_transfer = D(invoice_data.get("entertainment_input_tax"))
        transfer_items = (
            [{"id": "SUMMARY-ENT", "seller": "（汇总）", "item": "业务招待相关进项", "category": "entertainment", "tax": f2(potential_transfer)}]
            if potential_transfer > 0
            else []
        )
        invoice_count = int(invoice_data.get("invoice_count", 0))
    return {
        "output_tax": output_tax,
        "output_amount": output_amount,
        "input_tax_claimed": input_tax_claimed,
        "input_amount": input_amount,
        "potential_transfer": potential_transfer,
        "transfer_items": transfer_items,
        "invoice_count": invoice_count,
    }


def invoice_totals(invoice_data: dict[str, Any]) -> dict[str, Any]:
    """对外暴露的发票汇总（全部转成 float，便于写入状态与 JSON）。"""
    t = _invoice_totals(invoice_data)
    return {
        "output_tax_total": f2(t["output_tax"]),
        "output_amount_total": f2(t["output_amount"]),
        "input_tax_total": f2(t["input_tax_claimed"]),
        "input_amount_total": f2(t["input_amount"]),
        "entertainment_input_tax": f2(t["potential_transfer"]),
        "invoice_count": t["invoice_count"],
    }


def compute_vat(
    invoice_data: dict[str, Any],
    revenue: float,
    prior_credit: float = 0.0,
    recheck_flags: Iterable[str] = (),
) -> dict[str, Any]:
    """增值税测算。strict 模式下按规则对业务招待类进项作转出。"""
    flags = set(recheck_flags or ())
    t = _invoice_totals(invoice_data)
    output_tax = t["output_tax"]
    input_claimed = t["input_tax_claimed"]
    transfer_out = Decimal("0")
    transfer_items: list[dict[str, Any]] = []
    if RECHECK_ENTERTAINMENT in flags:
        transfer_out = t["potential_transfer"]
        transfer_items = t["transfer_items"]
    deductible_input = input_claimed - transfer_out
    prior = D(prior_credit)
    net = output_tax - deductible_input - prior
    if net >= 0:
        payable = net
        carryforward = Decimal("0")
    else:
        payable = Decimal("0")
        carryforward = -net
    rev = D(revenue)
    burden = (payable / rev) if rev > 0 else Decimal("0")
    return {
        "output_tax_total": f2(output_tax),
        "output_amount_total": f2(t["output_amount"]),
        "input_tax_claimed": f2(input_claimed),
        "transfer_out": f2(transfer_out),
        "transfer_out_items": transfer_items,
        "input_tax_deductible": f2(deductible_input),
        "prior_vat_credit": f2(prior),
        "vat_payable": f2(payable),
        "carryforward_to_next": f2(carryforward),
        "vat_burden": round(float(burden), 6),
        "potential_transfer_out": f2(t["potential_transfer"]),
        "recheck_flags_applied": sorted(flags),
        "formula": "应纳增值税 = 销项税额 - (已抵扣进项税额 - 进项税额转出) - 上期留抵税额",
    }


def compute_cit_preliminary(erp: dict[str, Any], enterprise: dict[str, Any]) -> dict[str, Any]:
    """企业所得税（并行分支预计算，尚未扣除附加税费）。"""
    revenue = D(erp.get("revenue"))
    cost = D(erp.get("cost"))
    expenses = D(erp.get("expenses_total"))
    entertainment = D(erp.get("entertainment_expense"))
    fines = D(erp.get("fines_expense"))
    profit_pre = revenue - cost - expenses
    ent_limit = min(entertainment * D("0.6"), revenue * D("0.005"))
    ent_allowed = min(entertainment, ent_limit)
    ent_add_back = entertainment - ent_allowed
    fines_add_back = fines if enterprise.get("fines_non_deductible", True) else Decimal("0")
    taxable_pre = profit_pre + ent_add_back + fines_add_back

    employees = int(enterprise.get("employees", 0) or 0)
    assets = D(enterprise.get("total_assets", 0))
    qualified = (
        bool(enterprise.get("small_low_profit"))
        and taxable_pre <= D("3000000")
        and employees <= 300
        and assets <= D("50000000")
    )
    return _cit_numbers(
        revenue=revenue,
        cost=cost,
        expenses=expenses,
        profit=profit_pre,
        ent_add_back=ent_add_back,
        fines_add_back=fines_add_back,
        taxable=taxable_pre,
        qualified=qualified,
        entertainment=entertainment,
        ent_limit=ent_limit,
        ent_allowed=ent_allowed,
        surtax_deducted=Decimal("0"),
        surtax_rule="待附加税费计算后扣除",
    )


def _cit_numbers(
    *,
    revenue: Decimal,
    cost: Decimal,
    expenses: Decimal,
    profit: Decimal,
    ent_add_back: Decimal,
    fines_add_back: Decimal,
    taxable: Decimal,
    qualified: bool,
    entertainment: Decimal,
    ent_limit: Decimal,
    ent_allowed: Decimal,
    surtax_deducted: Decimal,
    surtax_rule: str,
) -> dict[str, Any]:
    taxable = max(taxable, Decimal("0"))
    statutory = taxable * D("0.25")
    if qualified:
        actual = taxable * D("0.05")
        effective_rate = 0.05
    else:
        actual = statutory
        effective_rate = 0.25
    reduction = statutory - actual
    return {
        "revenue": f2(revenue),
        "cost": f2(cost),
        "expenses_total": f2(expenses),
        "accounting_profit": f2(profit),
        "entertainment_expense": f2(entertainment),
        "entertainment_deduction_limit": f2(ent_limit),
        "entertainment_deduction_allowed": f2(ent_allowed),
        "entertainment_add_back": f2(ent_add_back),
        "fines_add_back": f2(fines_add_back),
        "total_increase_adjustment": f2(ent_add_back + fines_add_back),
        "taxable_income": f2(taxable),
        "qualified_small_low_profit": bool(qualified),
        "statutory_rate": 0.25,
        "effective_rate": effective_rate,
        "statutory_tax": f2(statutory),
        "tax_reduction": f2(reduction),
        "cit_payable": f2(actual),
        "surtax_deducted": f2(surtax_deducted),
        "surtax_rule": surtax_rule,
    }


def finalize_cit(
    prelim: dict[str, Any],
    surtax_total: float,
    enterprise: dict[str, Any],
) -> dict[str, Any]:
    """在附加税费计算完成后，扣除税金及附加并重算企业所得税（与增值税分支并行后在此汇合）。"""
    surtax = D(surtax_total)
    revenue = D(prelim["revenue"])
    cost = D(prelim["cost"])
    expenses = D(prelim["expenses_total"])
    ent_add_back = D(prelim["entertainment_add_back"])
    fines_add_back = D(prelim["fines_add_back"])
    profit = D(prelim["accounting_profit"]) - surtax
    taxable = max(Decimal("0"), D(prelim["taxable_income"]) - surtax)
    qualified = (
        bool(enterprise.get("small_low_profit"))
        and taxable <= D("3000000")
        and int(enterprise.get("employees", 0) or 0) <= 300
        and D(enterprise.get("total_assets", 0)) <= D("50000000")
    )
    result = _cit_numbers(
        revenue=revenue,
        cost=cost,
        expenses=expenses,
        profit=profit,
        ent_add_back=ent_add_back,
        fines_add_back=fines_add_back,
        taxable=taxable,
        qualified=qualified,
        entertainment=D(prelim["entertainment_expense"]),
        ent_limit=D(prelim["entertainment_deduction_limit"]),
        ent_allowed=D(prelim["entertainment_deduction_allowed"]),
        surtax_deducted=surtax,
        surtax_rule="利润总额与应纳税所得额已扣除税金及附加（城建税、教育费附加、地方教育附加）",
    )
    result["preliminary"] = prelim
    result["finalized_after_surtax"] = True
    return result


def compute_surtax(vat_payable: float, small_low_profit: bool) -> dict[str, Any]:
    base = max(D(vat_payable), Decimal("0"))
    reduction_rate = D("0.5") if small_low_profit else Decimal("0")
    specs = [
        ("城市维护建设税", "city_maintenance", Decimal("0.07")),
        ("教育费附加", "education_surcharge", Decimal("0.03")),
        ("地方教育附加", "local_education_surcharge", Decimal("0.02")),
    ]
    items = []
    total_raw = Decimal("0")
    total_reduction = Decimal("0")
    total_actual = Decimal("0")
    for name, code, rate in specs:
        raw = base * rate
        reduction = raw * reduction_rate
        actual = raw - reduction
        items.append(
            {
                "name": name,
                "code": code,
                "rate": float(rate),
                "raw": f2(raw),
                "reduction": f2(reduction),
                "actual": f2(actual),
            }
        )
        total_raw += raw
        total_reduction += reduction
        total_actual += actual
    return {
        "tax_base": f2(base),
        "items": items,
        "total_raw": f2(total_raw),
        "total_reduction": f2(total_reduction),
        "total": f2(total_actual),
        "reduction_rate": float(reduction_rate),
        "reduced": bool(reduction_rate > 0),
        "rule": "附加税费 = 应纳增值税 × (7% + 3% + 2%) × 减征比例（小型微利企业 50%）",
    }


def compute_all(
    erp: dict[str, Any],
    invoice_data: dict[str, Any],
    enterprise: dict[str, Any],
    recheck_flags: Iterable[str] = (),
) -> dict[str, Any]:
    """一次性算税入口（供测试与 CLI 使用；图节点按并行分支分别调用内部函数）。"""
    vat = compute_vat(
        invoice_data,
        revenue=erp.get("revenue", 0),
        prior_credit=erp.get("prior_vat_credit", 0),
        recheck_flags=recheck_flags,
    )
    prelim = compute_cit_preliminary(erp, enterprise)
    surtax = compute_surtax(vat["vat_payable"], bool(enterprise.get("small_low_profit")))
    cit = finalize_cit(prelim, surtax["total"], enterprise)
    total_tax = D(vat["vat_payable"]) + D(surtax["total"]) + D(cit["cit_payable"])
    return {
        "vat_result": vat,
        "surtax_result": surtax,
        "cit_result": cit,
        "calc_result": {
            "tax_types": ["vat", "cit"],
            "vat_payable": vat["vat_payable"],
            "surtax_total": surtax["total"],
            "cit_payable": cit["cit_payable"],
            "total_tax": f2(total_tax),
            "vat_burden": vat["vat_burden"],
            "recheck_flags": sorted(set(recheck_flags or ())),
        },
    }
