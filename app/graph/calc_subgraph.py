"""Calculate 算税子图（8 个节点）。

流程：
  load_skill_packs → fetch_erp → fetch_invoice → merge_data
  → (Send 并行) calc_vat / calc_cit → calc_surtax (join) → verify_calc
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from app.domain.invoice_ingest import summarize_uploaded
from app.domain.tax_engine import (
    D,
    compute_cit_preliminary,
    compute_surtax,
    compute_vat,
    f2,
    finalize_cit,
    invoice_totals,
)
from app.graph.state import TaxState
from app.graph.trace import traced
from app.integrations.data_client import DataSourceUnavailable
from app.utils import money, now_iso, pct


def _period(state: dict[str, Any]) -> str:
    return state.get("enterprise", {}).get("tax_period") or state.get("requested_period") or "2026Q3"


class CalculateNodes:
    def __init__(self, svc):
        self.svc = svc

    # ------------------------------------------------------------------ 1
    @traced("load_skill_packs")
    async def load_skill_packs(self, state: TaxState) -> dict[str, Any]:
        skills = self.svc.skills
        loaded_before = list(state.get("loaded_skills", []))
        packs = dict(state.get("skill_packs", {}))
        metrics = skills.stage_metrics("calculate", loaded_before)
        newly: list[str] = []
        for name in skills.select_for_stage("calculate"):
            if name not in packs:
                packs[name] = skills.load_pack(name)
                newly.append(name)
        loaded_after = [n for n in skills.names() if n in packs]
        if newly or not state.get("skill_metrics"):
            skill_metrics = metrics
        else:
            skill_metrics = state.get("skill_metrics") or metrics
        if newly:
            msg = (
                f"按需加载 {len(newly)} 个规则包：{'、'.join(newly)}；跳过未用到的 {len(metrics['skipped'])} 个"
                f"（{'、'.join(metrics['skipped']) or '无'}），本阶段估算节省 ~{metrics['tokens_saved_this_stage']} tokens"
            )
        else:
            msg = f"规则包已加载（{len(loaded_after)}/4），复用已披露内容，不重复注入上下文"
        return {
            "loaded_skills": loaded_after,
            "skill_packs": packs,
            "skill_metrics": skill_metrics,
            "_event_message": msg,
            "_event_data": {"loaded": loaded_after, "newly_loaded": newly, "skill_metrics": skill_metrics},
        }

    # ------------------------------------------------------------------ 2
    @traced("fetch_erp")
    async def fetch_erp(self, state: TaxState) -> dict[str, Any]:
        res = await self.svc.data_client.fetch(
            source="erp",
            tenant_id=state["tenant_id"],
            enterprise_id=state["enterprise_id"],
            period=_period(state),
        )
        fetch_info = {k: v for k, v in res.items() if k != "data"}
        msg = (
            f"ERP 数据：{fetch_info['source_used']}（{fetch_info['degrade_label']}，尝试 {fetch_info['attempts']} 次，"
            f"{fetch_info['latency_ms']} ms）｜路径：{' → '.join(fetch_info['path'])}"
        )
        return {
            "erp_data": res["data"],
            "erp_fetch": fetch_info,
            "_event_message": msg,
            "_event_data": {"path": fetch_info["path"], "degrade_level": fetch_info["degrade_level"]},
        }

    # ------------------------------------------------------------------ 3
    @traced("fetch_invoice")
    async def fetch_invoice(self, state: TaxState) -> dict[str, Any]:
        tenant_id = state["tenant_id"]
        enterprise_id = state["enterprise_id"]
        period = _period(state)

        # 用户上传的发票优先：两个方向都上传时直接按上传内容计算；只传一个方向时，
        # 上传的方向覆盖上游同方向发票，另一方向仍从上游获取。
        rows = self.svc.db.list_uploaded_invoices(tenant_id, enterprise_id, period)
        uploaded = self.svc.db.uploaded_invoices_to_data(rows) if rows else None
        has_output = bool(uploaded and uploaded["output_invoices"])
        has_input = bool(uploaded and uploaded["input_invoices"])

        if uploaded and has_output and has_input:
            summary = summarize_uploaded(rows)
            fetch_info = {
                "source_used": "uploaded",
                "origin": "uploaded",
                "degrade_level": 0,
                "degrade_label": "上传发票导入",
                "confidence": 1.0,
                "attempts": 0,
                "path": [f"上传发票 → 命中 {len(rows)} 张（销项 {summary['output_count']} / 进项 {summary['input_count']}，逐张校验通过）"],
                "latency_ms": 0.0,
                "fetched_at": now_iso(),
                "uploaded_counts": {"output": summary["output_count"], "input": summary["input_count"]},
            }
            msg = (
                f"发票数据：上传发票导入（销项 {summary['output_count']} 张 / 进项 {summary['input_count']} 张；"
                f"按上传发票内容计算，未调用上游发票系统）"
            )
            return {
                "invoice_data": uploaded,
                "invoice_fetch": fetch_info,
                "_event_message": msg,
                "_event_data": {
                    "path": fetch_info["path"], "degrade_level": 0, "source_used": "uploaded",
                    "uploaded_counts": fetch_info["uploaded_counts"], "invoice_totals": summary,
                },
            }

        try:
            res = await self.svc.data_client.fetch(
                source="invoice",
                tenant_id=tenant_id,
                enterprise_id=enterprise_id,
                period=period,
            )
        except DataSourceUnavailable as exc:
            if uploaded:
                raise DataSourceUnavailable(
                    f"{exc}；上传发票只覆盖了{'销项' if has_output else '进项'}，另一方向仍需上游发票数据，无法完成计算"
                ) from exc
            raise
        fetch_info = {k: v for k, v in res.items() if k != "data"}

        if not uploaded:
            msg = (
                f"发票数据：{fetch_info['source_used']}（{fetch_info['degrade_label']}，尝试 {fetch_info['attempts']} 次，"
                f"{fetch_info['latency_ms']} ms）｜路径：{' → '.join(fetch_info['path'])}"
            )
            return {
                "invoice_data": res["data"],
                "invoice_fetch": fetch_info,
                "_event_message": msg,
                "_event_data": {"path": fetch_info["path"], "degrade_level": fetch_info["degrade_level"]},
            }

        # 只上传了一个方向：与上游明细合并（上传方向覆盖上游同方向）
        upstream_data = res["data"]
        if not (isinstance(upstream_data.get("output_invoices"), list) and isinstance(upstream_data.get("input_invoices"), list)):
            raise DataSourceUnavailable(
                "上游发票系统仅返回汇总数据，无法与上传发票合并；请同时上传销项与进项发票明细"
            )
        summary = summarize_uploaded(rows)
        merged = {
            "output_invoices": uploaded["output_invoices"] if has_output else upstream_data["output_invoices"],
            "input_invoices": uploaded["input_invoices"] if has_input else upstream_data["input_invoices"],
        }
        covered = "销项+进项" if (has_output and has_input) else ("销项" if has_output else "进项")
        upstream_used = "进项" if has_output else "销项"
        fetch_info = {
            **fetch_info,
            "source_used": f"uploaded+{fetch_info['source_used']}",
            "origin": "uploaded+upstream",
            "degrade_label": f"上传发票({covered})+上游({fetch_info['degrade_label']})",
            "path": [f"上传发票 → 覆盖{covered} {len(rows)} 张"] + list(fetch_info["path"]),
            "uploaded_counts": {"output": summary["output_count"], "input": summary["input_count"]},
        }
        msg = (
            f"发票数据：{fetch_info['source_used']}（{fetch_info['degrade_label']}）｜"
            f"{covered}按上传发票 {len(rows)} 张计算，{upstream_used}取上游｜路径：{' → '.join(fetch_info['path'])}"
        )
        return {
            "invoice_data": merged,
            "invoice_fetch": fetch_info,
            "_event_message": msg,
            "_event_data": {
                "path": fetch_info["path"], "degrade_level": fetch_info["degrade_level"],
                "source_used": fetch_info["source_used"], "uploaded_counts": fetch_info["uploaded_counts"],
            },
        }

    # ------------------------------------------------------------------ 4
    @traced("merge_data")
    async def merge_data(self, state: TaxState) -> dict[str, Any]:
        erp = state.get("erp_data", {})
        invoice = state.get("invoice_data", {})
        totals = invoice_totals(invoice)
        confidence = min(state.get("erp_fetch", {}).get("confidence", 1.0), state.get("invoice_fetch", {}).get("confidence", 1.0))
        degraded = max(state.get("erp_fetch", {}).get("degrade_level", 0), state.get("invoice_fetch", {}).get("degrade_level", 0))
        financials = {
            "revenue": erp.get("revenue"),
            "cost": erp.get("cost"),
            "expenses_total": erp.get("expenses_total"),
            "entertainment_expense": erp.get("entertainment_expense", 0),
            "fines_expense": erp.get("fines_expense", 0),
            "prior_vat_credit": erp.get("prior_vat_credit", 0),
            "invoice_totals": totals,
            "data_confidence": round(confidence, 2),
            "data_degrade_level": degraded,
            "revenue_invoice_diff": f2(D(erp.get("revenue")) - D(totals["output_amount_total"])),
        }
        return {
            "financials": financials,
            "_event_message": (
                f"数据口径合并：营业收入 {money(erp.get('revenue'))}；销项发票不含税 {money(totals['output_amount_total'])}；"
                f"已抵扣进项税额 {money(totals['input_tax_total'])}；数据置信度 {confidence:.2f}"
            ),
            "_event_data": {"invoice_totals": totals, "data_degrade_level": degraded},
        }

    # ------------------------------------------------------------------ 5
    @traced("calc_vat")
    async def calc_vat(self, state: TaxState) -> dict[str, Any]:
        erp = state.get("erp_data", {})
        flags = list(state.get("recheck_flags", []))
        vat = compute_vat(
            state.get("invoice_data", {}),
            revenue=erp.get("revenue", 0),
            prior_credit=erp.get("prior_vat_credit", 0),
            recheck_flags=flags,
        )
        calc_round = int(state.get("calc_round", 0)) + 1
        recheck_applied = list(state.get("recheck_applied", []))
        if vat["transfer_out"] > 0 and flags:
            item = {
                "flag": flags[-1],
                "rule": "业务招待类进项发票不得抵扣，已作进项税额转出",
                "amount": vat["transfer_out"],
                "items": vat.get("transfer_out_items", []),
                "round": calc_round,
            }
            if not any(x.get("flag") == item["flag"] for x in recheck_applied):
                recheck_applied.append(item)
        msg = (
            f"应纳增值税 {money(vat['vat_payable'])} = 销项 {money(vat['output_tax_total'])} − "
            f"(已抵扣进项 {money(vat['input_tax_claimed'])} − 进项转出 {money(vat['transfer_out'])}) − 留抵 {money(vat['prior_vat_credit'])}；"
            f"税负率 {pct(vat['vat_burden'])}（第 {calc_round} 轮）"
        )
        return {
            "vat_result": vat,
            "calc_round": calc_round,
            "recheck_applied": recheck_applied,
            "_event_message": msg,
            "_event_data": {"vat_payable": vat["vat_payable"], "transfer_out": vat["transfer_out"], "round": calc_round},
        }

    # ------------------------------------------------------------------ 6
    @traced("calc_cit")
    async def calc_cit(self, state: TaxState) -> dict[str, Any]:
        erp = state.get("erp_data", {})
        enterprise = state.get("enterprise", {})
        prelim = compute_cit_preliminary(erp, enterprise)
        msg = (
            f"企业所得税预计算（并行分支）：会计利润（未扣附加税）{money(prelim['accounting_profit'])}；"
            f"业务招待费调增 {money(prelim['entertainment_add_back'])}，罚款调增 {money(prelim['fines_add_back'])}；"
            f"应纳税所得额（待扣附加税）{money(prelim['taxable_income'])}"
        )
        return {
            "cit_result": prelim,
            "_event_message": msg,
            "_event_data": {"taxable_income_pre": prelim["taxable_income"], "qualified": prelim["qualified_small_low_profit"]},
        }

    # ------------------------------------------------------------------ 7 (join)
    @traced("calc_surtax")
    async def calc_surtax(self, state: TaxState) -> dict[str, Any]:
        enterprise = state.get("enterprise", {})
        vat = state.get("vat_result", {})
        prelim = state.get("cit_result", {})
        surtax = compute_surtax(vat.get("vat_payable", 0), bool(enterprise.get("small_low_profit")))
        cit = finalize_cit(prelim, surtax["total"], enterprise)
        calc_result = {
            "tax_types": ["vat", "cit"],
            "vat_payable": vat.get("vat_payable", 0.0),
            "surtax_total": surtax["total"],
            "cit_payable": cit["cit_payable"],
            "total_tax": f2(D(vat.get("vat_payable", 0)) + D(surtax["total"]) + D(cit["cit_payable"])),
            "vat_burden": vat.get("vat_burden", 0.0),
            "recheck_flags": list(state.get("recheck_flags", [])),
            "round": state.get("calc_round", 1),
        }
        msg = (
            f"汇合完成：附加税费 {money(surtax['total'])}（{'减半征收' if surtax['reduced'] else '全额'}）；"
            f"企业所得税 {money(cit['cit_payable'])}（应纳税所得额 {money(cit['taxable_income'])} × {pct(cit['effective_rate'], 1)}）；"
            f"应纳税费合计 {money(calc_result['total_tax'])}"
        )
        return {
            "surtax_result": surtax,
            "cit_result": cit,
            "calc_result": calc_result,
            "_event_message": msg,
            "_event_data": {"total_tax": calc_result["total_tax"], "cit_payable": cit["cit_payable"], "surtax_total": surtax["total"]},
        }

    # ------------------------------------------------------------------ 8
    @traced("verify_calc")
    async def verify_calc(self, state: TaxState) -> dict[str, Any]:
        vat = state.get("vat_result", {})
        surtax = state.get("surtax_result", {})
        cit = state.get("cit_result", {})
        calc = state.get("calc_result", {})
        erp = state.get("erp_data", {})
        totals = invoice_totals(state.get("invoice_data", {}))

        def chk(cid: str, name: str, left: Any, right: Any, tol: float = 0.01) -> dict[str, Any]:
            diff = D(left) - D(right)
            return {
                "id": cid,
                "name": name,
                "left": f2(left),
                "right": f2(right),
                "diff": f2(diff),
                "status": "pass" if abs(diff) <= D(tol) else "fail",
            }

        checks = [
            {"id": "CALC-01", "name": "应纳增值税 ≥ 0", "left": vat.get("vat_payable"), "right": 0, "diff": None,
             "status": "pass" if D(vat.get("vat_payable")) >= 0 else "fail"},
            {"id": "CALC-02", "name": "应纳企业所得税 ≥ 0", "left": cit.get("cit_payable"), "right": 0, "diff": None,
             "status": "pass" if D(cit.get("cit_payable")) >= 0 else "fail"},
            chk("CALC-03", "附加税费计税基数 = 应纳增值税", surtax.get("tax_base"), vat.get("vat_payable")),
            chk("CALC-04", "应纳税费合计 = 增值税 + 附加税费 + 企业所得税",
                calc.get("total_tax"), D(vat.get("vat_payable")) + D(surtax.get("total")) + D(cit.get("cit_payable"))),
            chk("CALC-05", "销项发票不含税合计 = 营业收入", totals["output_amount_total"], erp.get("revenue")),
            chk("CALC-06", "销项税额 = 销项发票税额合计", vat.get("output_tax_total"), totals["output_tax_total"]),
        ]
        errors = [c["name"] for c in checks if c["status"] == "fail" and c["id"] in ("CALC-01", "CALC-02", "CALC-03", "CALC-04")]
        warnings_new = [c["name"] for c in checks if c["status"] == "fail" and c["id"] in ("CALC-05", "CALC-06")]
        warnings = list(state.get("calc_warnings", []))
        for w in warnings_new:
            if w not in warnings:
                warnings.append(w)
        passed = sum(1 for c in checks if c["status"] == "pass")
        msg = f"计算校验 {passed}/{len(checks)} 项通过" + (f"；警告：{'；'.join(warnings_new)}" if warnings_new else "；无警告")
        return {
            "calc_checks": checks,
            "calc_errors": errors,
            "calc_warnings": warnings,
            "_event_message": msg,
        }
