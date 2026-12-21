"""Audit 风控子图（6 个节点）：FastMCP 只读检索、确定性风险评分、条件回退、HITL、幂等提交。"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from langgraph.types import interrupt

from app.domain.tax_engine import D, RECHECK_ENTERTAINMENT, invoice_totals
from app.graph.orchestrator import DATA_DISCLAIMER, clean_fetch, tax_summary
from app.graph.state import TaxState
from app.graph.trace import traced
from app.utils import money, now_iso, pct


class AuditNodes:
    def __init__(self, svc):
        self.svc = svc

    # ------------------------------------------------------------------ 1
    @traced("audit_plan")
    async def audit_plan(self, state: TaxState) -> dict[str, Any]:
        skills = self.svc.skills
        packs = dict(state.get("skill_packs", {}))
        newly = []
        if "risk_audit" not in packs:
            packs["risk_audit"] = skills.load_pack("risk_audit")
            newly.append("risk_audit")
        loaded = list(state.get("loaded_skills", []))
        for name in newly:
            if name not in loaded:
                loaded.append(name)
        loaded = [n for n in skills.names() if n in loaded]
        rules = packs["risk_audit"]["rules"]
        plan = {
            "skill": "risk_audit",
            "skill_loaded_now": newly,
            "checks": [
                "vat_burden_vs_threshold",
                "entertainment_input_transfer_out",
                "revenue_invoice_consistency",
                "reconciliation",
                "cit_rate_sanity",
                "data_degradation",
                "history_burden_drop",
            ],
            "max_auto_loopbacks": rules.get("decision", {}).get("max_auto_loopbacks", 1),
            "loopback_action": rules.get("decision", {}).get("loopback_action", RECHECK_ENTERTAINMENT),
            "risk_score_high": rules.get("decision", {}).get("risk_score_high", 60),
        }
        msg = (
            f"加载风控规则包 risk_audit（本次新加载 {len(newly)} 个，当前 {len(loaded)}/4）；"
            f"确定 {len(plan['checks'])} 项核查，最大自动回退 {plan['max_auto_loopbacks']} 次"
        )
        return {
            "audit_plan": plan,
            "skill_packs": packs,
            "loaded_skills": loaded,
            "audit_retry_count": state.get("audit_retry_count", 0),
            "loopback_history": state.get("loopback_history", []),
            "_event_message": msg,
        }

    # ------------------------------------------------------------------ 2
    @traced("retrieve_policy")
    async def retrieve_policy(self, state: TaxState) -> dict[str, Any]:
        ent = state.get("enterprise", {})
        tenant_id = state["tenant_id"]
        enterprise_id = state["enterprise_id"]
        tools_called: list[str] = []
        async with self.svc.mcp.session() as client:
            r = await client.call_tool("get_enterprise_profile", {"tenant_id": tenant_id, "enterprise_id": enterprise_id})
            profile_res = r.data if hasattr(r, "data") else r
            tools_called.append("get_enterprise_profile")
            r = await client.call_tool("get_industry_benchmark", {"industry": ent.get("industry", "")})
            bench_res = r.data if hasattr(r, "data") else r
            tools_called.append("get_industry_benchmark")
            r = await client.call_tool("get_historical_filings", {"tenant_id": tenant_id, "enterprise_id": enterprise_id})
            hist_res = r.data if hasattr(r, "data") else r
            tools_called.append("get_historical_filings")
            query = (
                f"增值税税负率偏低 进项税额转出 业务招待费 企业所得税 小型微利企业 {ent.get('industry', '')}"
            )
            r = await client.call_tool("search_policy_knowledge", {"query": query, "top_k": 3})
            pol_res = r.data if hasattr(r, "data") else r
            tools_called.append("search_policy_knowledge")
        evidence = pol_res.get("results", []) if isinstance(pol_res, dict) else []
        benchmark = bench_res if isinstance(bench_res, dict) else {}
        history = hist_res.get("filings", []) if isinstance(hist_res, dict) else []
        warn = benchmark.get("warn_vat_burden")
        msg = (
            f"FastMCP 只读工具 ×{len(tools_called)}：企业档案 found={profile_res.get('found') if isinstance(profile_res, dict) else '?'}；"
            f"行业基准预警阈值 {pct(warn) if warn is not None else 'N/A'}；历史申报 {len(history)} 条；"
            f"政策 top{len(evidence)}：{'、'.join(e.get('id', '') for e in evidence) or '无'}"
        )
        return {
            "industry_benchmark": benchmark,
            "policy_evidence": evidence,
            "historical_from_mcp": history,
            "audit_mcp_tools": tools_called,
            "_event_message": msg,
            "_event_data": {"tools": tools_called, "evidence_ids": [e.get("id") for e in evidence]},
        }

    # ------------------------------------------------------------------ 3
    @traced("check_metrics")
    async def check_metrics(self, state: TaxState) -> dict[str, Any]:
        ent = state.get("enterprise", {})
        erp = state.get("erp_data", {})
        invoice = state.get("invoice_data", {})
        vat = state.get("vat_result", {})
        cit = state.get("cit_result", {})
        recon = state.get("reconciliation", {}) or {}
        bench = state.get("industry_benchmark", {}) or {}
        erp_fetch = state.get("erp_fetch", {}) or {}
        inv_fetch = state.get("invoice_fetch", {}) or {}
        totals = invoice_totals(invoice)
        audit_rules = (state.get("skill_packs", {}).get("risk_audit", {}) or {}).get("rules", {})
        risk_rules = audit_rules.get("risk_rules", {})
        handler = audit_rules.get("decision", {})
        score_high = handler.get("risk_score_high", 60)

        revenue = D(erp.get("revenue"))
        vat_payable = D(vat.get("vat_payable"))
        vat_burden = float(vat.get("vat_burden", 0.0))
        threshold = float(ent.get("vat_burden_warn", bench.get("warn_vat_burden", 0.0)))
        avg_burden = float(bench.get("avg_vat_burden", threshold))
        flags = list(state.get("recheck_flags", []))
        potential_ent = D(vat.get("potential_transfer_out"))
        already_rechecked = RECHECK_ENTERTAINMENT in flags
        pending_ent = potential_ent if (potential_ent > 0 and not already_rechecked) else Decimal("0")
        output_amount_total = D(totals["output_amount_total"])
        revenue_invoice_diff = revenue - output_amount_total
        mismatch = abs(revenue_invoice_diff) > D("0.01")
        degrade_level = max(int(erp_fetch.get("degrade_level", 0) or 0), int(inv_fetch.get("degrade_level", 0) or 0))
        hist = state.get("historical_filings", []) or state.get("historical_from_mcp", []) or []
        hist_revenue = sum((D(h.get("revenue")) for h in hist), Decimal("0"))
        hist_avg_burden = (
            float(sum((D(h.get("vat_burden")) * D(h.get("revenue")) for h in hist), Decimal("0")) / hist_revenue)
            if hist_revenue > 0
            else None
        )

        risks: list[dict[str, Any]] = []

        def add_risk(code: str, title: str, detail: str, suggestion: str, loopback_action: str | None = None,
                     severity_override: str | None = None, score_override: int | None = None) -> None:
            cfg = risk_rules.get(code, {})
            risks.append(
                {
                    "code": code,
                    "title": title,
                    "severity": severity_override or cfg.get("severity", "medium"),
                    "score": int(score_override if score_override is not None else cfg.get("score", 15)),
                    "detail": detail,
                    "suggestion": suggestion,
                    "loopback_action": loopback_action,
                }
            )

        if threshold > 0 and vat_burden < threshold:
            add_risk(
                "VAT_BURDEN_LOW",
                "增值税税负率低于行业预警阈值",
                f"增值税税负率 {pct(vat_burden)} 低于预警阈值 {pct(threshold)}（行业均值 {pct(avg_burden)}）",
                "核查进项抵扣完整性、收入完整性与视同销售事项；必要时转人工复核",
                loopback_action=RECHECK_ENTERTAINMENT if pending_ent > 0 else None,
            )
        if pending_ent > 0:
            add_risk(
                "INPUT_TRANSFER_OUT_MISSING",
                "业务招待类进项已抵扣但未作转出",
                f"存在业务招待类进项发票已抵扣但未作进项税额转出，涉及税额 {money(pending_ent)}",
                "按规则对业务招待类进项作转出并重算增值税、附加税费与企业所得税",
                loopback_action=RECHECK_ENTERTAINMENT,
            )
        if recon and not recon.get("all_passed", True):
            add_risk(
                "RECONCILIATION_FAILED",
                "申报表表间勾稽校验未通过",
                f"勾稽校验未通过：{', '.join(recon.get('failed_ids', []))}",
                "修正基础数据或申报表公式后重新生成申报表",
            )
        qualified = bool(cit.get("qualified_small_low_profit"))
        expected_rate = 0.05 if qualified else 0.25
        eff_rate = float(cit.get("effective_rate", 0.0) or 0.0)
        if D(cit.get("cit_payable")) < 0 or abs(eff_rate - expected_rate) > 1e-6:
            add_risk(
                "CIT_RATE_ABNORMAL",
                "企业所得税实际税负异常",
                f"企业所得税实际税负 {pct(eff_rate)} 与预期 {pct(expected_rate)} 不一致",
                "核查小型微利企业资格与减免税额计算",
            )
        if degrade_level >= 2:
            if degrade_level >= 3:
                add_risk(
                    "DATA_DEGRADED_KEYWORD",
                    "上游数据降级为关键字兜底",
                    "ERP/发票主源、备用源、缓存均不可用，当前使用关键字摘要兜底数据（置信度 0.55）",
                    "数据完整性不足，强烈建议人工核对后再决定是否申报",
                )
            else:
                add_risk(
                    "DATA_DEGRADED_CACHE",
                    "上游数据来自缓存快照",
                    "ERP/发票主源与备用源均不可用，当前使用缓存快照数据（置信度 0.78）",
                    "人工确认缓存数据与最新账务一致后再申报",
                )
        if mismatch:
            add_risk(
                "REVENUE_INVOICE_MISMATCH",
                "营业收入与销项发票金额不一致",
                f"ERP 营业收入 {money(revenue)} 与销项发票不含税合计 {money(output_amount_total)} 相差 {money(revenue_invoice_diff)}",
                "核对未开票收入、跨期发票或 ERP 入账口径",
            )
        if hist_avg_burden is not None and threshold > 0 and vat_burden < threshold and vat_burden < hist_avg_burden * 0.5:
            add_risk(
                "HISTORY_BURDEN_DROP",
                "税负率较历史均值大幅下降",
                f"本期增值税税负率 {pct(vat_burden)} 不足历史加权平均 {pct(hist_avg_burden)} 的 50%",
                "结合本期进项结构变化核实税负骤降原因",
            )

        risk_score = min(100, sum(r["score"] for r in risks))
        has_high = any(r["severity"] == "high" for r in risks)
        has_medium = any(r["severity"] == "medium" for r in risks)
        if risk_score >= score_high or has_high:
            risk_level = "high"
        elif risk_score >= 15 or has_medium:
            risk_level = "medium"
        else:
            risk_level = "low"

        metrics = {
            "enterprise_name": ent.get("name"),
            "period": ent.get("tax_period"),
            "vat_burden": vat_burden,
            "vat_burden_warn_threshold": threshold,
            "industry_avg_vat_burden": avg_burden,
            "vat_burden_below_threshold": bool(threshold > 0 and vat_burden < threshold),
            "history_avg_vat_burden": round(hist_avg_burden, 6) if hist_avg_burden is not None else None,
            "history_periods": [h.get("period") for h in hist],
            "vat_payable": vat.get("vat_payable"),
            "output_tax_total": vat.get("output_tax_total"),
            "input_tax_claimed": vat.get("input_tax_claimed"),
            "input_tax_deductible": vat.get("input_tax_deductible"),
            "transfer_out": vat.get("transfer_out"),
            "potential_transfer_out": vat.get("potential_transfer_out"),
            "pending_entertainment_transfer_out": float(pending_ent),
            "recheck_flags": flags,
            "calc_round": state.get("calc_round", 1),
            "revenue": float(revenue),
            "output_amount_total": float(output_amount_total),
            "revenue_invoice_diff": float(revenue_invoice_diff),
            "revenue_invoice_consistent": not mismatch,
            "reconciliation": {"passed": recon.get("passed"), "total": recon.get("total"), "failed_ids": recon.get("failed_ids", [])},
            "data_degrade_level": degrade_level,
            "data_sources": {"erp": erp_fetch.get("source_used"), "invoice": inv_fetch.get("source_used")},
            "data_confidence": min(erp_fetch.get("confidence", 1.0) or 1.0, inv_fetch.get("confidence", 1.0) or 1.0),
            "cit_effective_rate": eff_rate,
            "qualified_small_low_profit": qualified,
            "risk_score": risk_score,
            "risk_level": risk_level,
        }
        msg = (
            f"风控指标：增值税税负率 {pct(vat_burden)}（预警阈值 {pct(threshold)}，历史均值 "
            f"{pct(hist_avg_burden) if hist_avg_burden is not None else 'N/A'}）；"
            f"待转出进项 {money(pending_ent)}；数据降级等级 L{degrade_level}；"
            f"命中风险 {len(risks)} 项，评分 {risk_score} → {risk_level}"
        )
        return {
            "audit_metrics": metrics,
            "risks": risks,
            "risk_score": risk_score,
            "risk_level": risk_level,
            "_event_message": msg,
            "_event_data": {"risk_score": risk_score, "risk_level": risk_level, "risk_codes": [r["code"] for r in risks]},
        }

    # ------------------------------------------------------------------ 4
    @traced("risk_decision")
    async def risk_decision(self, state: TaxState) -> dict[str, Any]:
        risk_level = state.get("risk_level", "low")
        risks = state.get("risks", []) or []
        retry_count = int(state.get("audit_retry_count", 0))
        rules = (state.get("skill_packs", {}).get("risk_audit", {}) or {}).get("rules", {})
        max_loopbacks = int(rules.get("decision", {}).get("max_auto_loopbacks", 1))
        loopback_risks = [r for r in risks if r.get("loopback_action")]
        if risk_level == "high" and retry_count < max_loopbacks and loopback_risks:
            action = loopback_risks[0]["loopback_action"]
            flags = list(state.get("recheck_flags", []))
            if action not in flags:
                flags.append(action)
            history = list(state.get("loopback_history", []))
            vat = state.get("vat_result", {})
            record = {
                "index": len(history) + 1,
                "from_round": state.get("calc_round", 1),
                "reason": loopback_risks[0]["detail"],
                "action": action,
                "action_label": "对业务招待类进项作转出并重新计算税款与申报表",
                "triggered_by": [r["code"] for r in risks],
                "risk_score_before": state.get("risk_score"),
                "risk_level_before": risk_level,
                "before": {
                    "vat_payable": vat.get("vat_payable"),
                    "vat_burden": vat.get("vat_burden"),
                    "total_tax": (state.get("calc_result") or {}).get("total_tax"),
                },
                "at": now_iso(),
            }
            history.append(record)
            msg = (
                f"风控判定高风险 → 条件边触发循环回退 Calculate（第 {retry_count + 1}/{max_loopbacks} 次）："
                f"{loopback_risks[0]['title']}；回退动作：{record['action_label']}"
            )
            return {
                "risk_decision": "loopback",
                "audit_retry_count": retry_count + 1,
                "recheck_flags": flags,
                "loopback_history": history,
                "_event_message": msg,
                "_event_data": {"loopback": record},
            }
        if risk_level == "high":
            msg = "风险等级仍为 high，已达最大自动重算次数或无安全回退动作 → 转人工审批（interrupt 挂起）"
        elif risk_level == "medium":
            msg = "存在中等风险提示 → 转人工审批确认（interrupt 挂起）"
        else:
            msg = "风险等级 low → 进入人工审批确认（interrupt 挂起）"
        return {
            "risk_decision": "human",
            "_event_message": msg,
            "_event_data": {"risk_level": risk_level, "risk_score": state.get("risk_score", 0)},
        }

    # ------------------------------------------------------------------ 5
    @traced("approval_gate")
    async def approval_gate(self, state: TaxState) -> dict[str, Any]:
        payload = self._build_approval_payload(state)
        decision = interrupt(payload)
        if isinstance(decision, str):
            decision = {"decision": decision}
        if not isinstance(decision, dict):
            decision = {"decision": "reject", "comment": "无效的审批输入，按驳回处理"}
        raw = str(decision.get("decision", "")).strip().lower()
        approved = raw in ("approve", "approved", "agree", "yes", "同意", "同意申报")
        approval = {
            "decision": "approve" if approved else "reject",
            "comment": str(decision.get("comment", "") or ""),
            "approver": str(decision.get("approver", "") or "unknown"),
            "approver_username": str(decision.get("approver_username", "") or ""),
            "approver_role": str(decision.get("approver_role", "") or ""),
            "decided_at": decision.get("decided_at") or now_iso(),
        }
        msg = (
            f"人工审批完成：{'同意申报' if approved else '驳回'}（审批人 {approval['approver']}；意见：{approval['comment'] or '无'}）"
        )
        return {
            "approval_payload": payload,
            "approval": approval,
            "_event_message": msg,
            "_event_data": approval,
        }

    @staticmethod
    def _build_approval_payload(state: TaxState) -> dict[str, Any]:
        ent = state.get("enterprise", {})
        pkg = state.get("filing_package", {})
        recon = state.get("reconciliation", {})
        return {
            "type": "approval_required",
            "thread_id": state.get("thread_id"),
            "title": "申报前人工复核",
            "enterprise": {
                "id": ent.get("id"),
                "name": ent.get("name"),
                "taxpayer_id": ent.get("taxpayer_id"),
                "industry": ent.get("industry"),
                "period": ent.get("tax_period"),
                "small_low_profit": ent.get("small_low_profit"),
            },
            "tax_summary": tax_summary(state),
            "calc_round": state.get("calc_round", 1),
            "risk_level": state.get("risk_level"),
            "risk_score": state.get("risk_score"),
            "risks": state.get("risks", []),
            "audit_metrics": state.get("audit_metrics", {}),
            "loopback_history": state.get("loopback_history", []),
            "recheck_applied": state.get("recheck_applied", []),
            "data_sources": {
                "erp": clean_fetch(state.get("erp_fetch")),
                "invoice": clean_fetch(state.get("invoice_fetch")),
            },
            "filing": {
                "package_id": pkg.get("package_id"),
                "checksum": pkg.get("checksum"),
                "round": pkg.get("round"),
                "reconciliation": {
                    "passed": recon.get("passed"),
                    "total": recon.get("total"),
                    "failed_ids": recon.get("failed_ids", []),
                },
                "vat_return_rows": (state.get("vat_return") or {}).get("rows", []),
                "cit_return_rows": (state.get("cit_return") or {}).get("rows", []),
            },
            "policy_evidence": [
                {"id": e.get("id"), "title": e.get("title"), "doc_no": e.get("doc_no")}
                for e in state.get("policy_evidence", [])
            ],
            "skills_loaded": state.get("loaded_skills", []),
            "hint": "请核对税款计算、风险提示和数据来源后选择「同意申报」或「驳回」。同意后系统将使用幂等键提交，重复确认不会重复申报。",
            "disclaimer": DATA_DISCLAIMER,
        }

    # ------------------------------------------------------------------ 6
    @traced("submit_filing")
    async def submit_filing(self, state: TaxState) -> dict[str, Any]:
        approval = state.get("approval", {}) or {}
        if approval.get("decision") != "approve":
            raise RuntimeError("未获审批同意，禁止提交申报")
        pkg = state.get("filing_package", {}) or {}
        ent = state.get("enterprise", {}) or {}
        period = ent.get("tax_period") or state.get("requested_period") or "2026Q3"
        submission = self.svc.submissions.submit(
            tenant_id=state["tenant_id"],
            thread_id=state.get("thread_id"),
            enterprise_id=ent["id"],
            tax_period=period,
            package_checksum=pkg["checksum"],
            payload={"package_id": pkg.get("package_id"), "checksum": pkg.get("checksum"), "round": pkg.get("round")},
        )
        replay = bool(submission.get("idempotent_replay"))
        msg = (
            f"{'幂等重放：复用原受理回执' if replay else '申报提交成功'} {submission['receipt_no']}；"
            f"幂等键 {submission['idempotency_key']}"
        )
        return {
            "submission": submission,
            "_event_message": msg,
            "_event_data": {"receipt_no": submission["receipt_no"], "idempotency_key": submission["idempotency_key"], "idempotent_replay": replay},
        }
