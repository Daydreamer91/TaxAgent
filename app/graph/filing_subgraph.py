"""Filing 申报子图（5 个节点）：生成申报表草稿、表间勾稽、打包。"""
from __future__ import annotations

import re
from typing import Any

from app.domain.filing import (
    build_cit_return,
    build_filing_package,
    build_vat_return,
    run_reconciliation,
)
from app.graph.state import TaxState
from app.graph.trace import traced
from app.utils import money, now_iso


def _due_date(period: str) -> str:
    m = re.match(r"^(\d{4})Q([1-4])$", period or "")
    if not m:
        return ""
    year, q = int(m.group(1)), int(m.group(2))
    if q == 4:
        return f"{year + 1}-01-15（演示，不考虑节假日顺延）"
    return f"{year}-{q * 3 + 1:02d}-15（演示，不考虑节假日顺延）"


class FilingNodes:
    def __init__(self, svc):
        self.svc = svc

    @traced("prepare_returns")
    async def prepare_returns(self, state: TaxState) -> dict[str, Any]:
        ent = state.get("enterprise", {})
        period = ent.get("tax_period") or state.get("requested_period") or "2026Q3"
        meta = {
            "taxpayer_name": ent.get("name"),
            "taxpayer_id": ent.get("taxpayer_id"),
            "period": period,
            "due_date": _due_date(period),
            "generated_at": now_iso(),
            "calc_round": state.get("calc_round", 1),
            "forms": ["增值税及附加税费申报表（一般纳税人适用·演示简表）", "企业所得税月（季）度预缴纳税申报表（A类·演示简表）"],
        }
        return {
            "filing_meta": meta,
            "_event_message": f"申报表草稿准备完成：{ent.get('name')}，税款所属期 {period}，申报期限 {meta['due_date']}",
        }

    @traced("fill_vat_return")
    async def fill_vat_return(self, state: TaxState) -> dict[str, Any]:
        ent = state.get("enterprise", {})
        period = ent.get("tax_period") or state.get("requested_period") or "2026Q3"
        vat_return = build_vat_return(ent, period, state.get("vat_result", {}), state.get("surtax_result", {}))
        return {
            "vat_return": vat_return,
            "_event_message": (
                f"增值税申报表草稿已填列 {len(vat_return['rows'])} 行：应纳税额 {money(vat_return['vat_payable'])}，"
                f"附加税费 {money(vat_return['surtax_total'])}，进项税额转出 {money(vat_return['transfer_out'])}"
            ),
        }

    @traced("fill_cit_return")
    async def fill_cit_return(self, state: TaxState) -> dict[str, Any]:
        ent = state.get("enterprise", {})
        period = ent.get("tax_period") or state.get("requested_period") or "2026Q3"
        cit_return = build_cit_return(ent, period, state.get("cit_result", {}))
        return {
            "cit_return": cit_return,
            "_event_message": (
                f"企业所得税预缴表草稿已填列 {len(cit_return['rows'])} 行：利润总额 {money(cit_return['profit_total'])}，"
                f"纳税调增 {money(cit_return['total_increase_adjustment'])}，应纳税所得额 {money(cit_return['taxable_income'])}，"
                f"减免税额 {money(cit_return['tax_reduction'])}，实际应纳 {money(cit_return['cit_payable'])}"
            ),
        }

    @traced("reconcile_returns")
    async def reconcile_returns(self, state: TaxState) -> dict[str, Any]:
        recon = run_reconciliation(
            state.get("erp_data", {}),
            state.get("invoice_data", {}),
            state.get("vat_result", {}),
            state.get("surtax_result", {}),
            state.get("cit_result", {}),
            state.get("vat_return", {}),
            state.get("cit_return", {}),
        )
        failed = [c for c in recon["checks"] if c["status"] == "fail"]
        msg = f"表间勾稽校验：{recon['passed']}/{recon['total']} 通过" + (
            f"；未通过：{'、'.join(c['id'] + ' ' + c['name'] for c in failed)}" if failed else "；全部通过"
        )
        return {
            "reconciliation": recon,
            "_event_message": msg,
            "_event_data": {"passed": recon["passed"], "total": recon["total"], "failed_ids": recon["failed_ids"]},
        }

    @traced("package_returns")
    async def package_returns(self, state: TaxState) -> dict[str, Any]:
        ent = state.get("enterprise", {})
        period = ent.get("tax_period") or state.get("requested_period") or "2026Q3"
        pkg = build_filing_package(
            ent,
            period,
            state.get("vat_return", {}),
            state.get("cit_return", {}),
            state.get("reconciliation", {}),
            state.get("calc_round", 1),
            now_iso(),
        )
        return {
            "filing_package": pkg,
            "_event_message": f"申报表已打包：{pkg['package_id']}；checksum {pkg['checksum']}；第 {pkg['round']} 轮计算",
            "_event_data": {"package_id": pkg["package_id"], "checksum": pkg["checksum"], "round": pkg["round"]},
        }
