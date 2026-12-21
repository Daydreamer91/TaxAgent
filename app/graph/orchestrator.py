"""Orchestrator 总控节点（4 个）：记忆加载、意图路由、任务规划、响应组装。"""
from __future__ import annotations

import time
from typing import Any

from app.graph.registry import INTENT_LABELS
from app.graph.state import TaxState
from app.graph.trace import traced
from app.utils import money, now_iso, pct

DATA_DISCLAIMER = (
    "本结果为演示环境生成的算例，企业与金额均为虚构合成数据，按简化口径测算；"
    "不构成真实申报、税务鉴证或涉税咨询意见，正式申报请以现行税收法规及主管税务机关口径为准。"
)


def clean_fetch(fetch: dict[str, Any] | None) -> dict[str, Any]:
    f = fetch or {}
    return {
        "source_used": f.get("source_used"),
        "origin": f.get("origin"),
        "degrade_level": f.get("degrade_level"),
        "degrade_label": f.get("degrade_label"),
        "confidence": f.get("confidence"),
        "attempts": f.get("attempts"),
        "latency_ms": f.get("latency_ms"),
        "path": f.get("path", []),
        "cached_at": f.get("cached_at"),
        "uploaded_counts": f.get("uploaded_counts"),
    }


def tax_summary(state: dict[str, Any]) -> dict[str, Any]:
    vat = state.get("vat_result") or {}
    surtax = state.get("surtax_result") or {}
    cit = state.get("cit_result") or {}
    return {
        "vat_payable": vat.get("vat_payable"),
        "output_tax_total": vat.get("output_tax_total"),
        "input_tax_claimed": vat.get("input_tax_claimed"),
        "transfer_out": vat.get("transfer_out", 0.0),
        "input_tax_deductible": vat.get("input_tax_deductible"),
        "vat_burden": vat.get("vat_burden"),
        "surtax_total": surtax.get("total"),
        "cit_payable": cit.get("cit_payable"),
        "taxable_income": cit.get("taxable_income"),
        "cit_effective_rate": cit.get("effective_rate"),
        "total_tax": (state.get("calc_result") or {}).get("total_tax"),
    }


def _build_tax_lines(state: dict[str, Any]) -> list[str]:
    vat = state.get("vat_result") or {}
    surtax = state.get("surtax_result") or {}
    cit = state.get("cit_result") or {}
    total = (state.get("calc_result") or {}).get("total_tax")
    lines = [
        f"1. 增值税：应纳 {money(vat.get('vat_payable'))}（销项 {money(vat.get('output_tax_total'))}，"
        f"已抵扣进项 {money(vat.get('input_tax_claimed'))}，其中进项税额转出 {money(vat.get('transfer_out', 0.0))}，"
        f"可抵扣进项 {money(vat.get('input_tax_deductible'))}）",
        f"   增值税税负率：{pct(vat.get('vat_burden'))}",
        f"2. 附加税费：{money(surtax.get('total'))}（{'小型微利企业减半征收' if surtax.get('reduced') else '不享受减半'}）",
        f"3. 企业所得税：{money(cit.get('cit_payable'))}（应纳税所得额 {money(cit.get('taxable_income'))}，"
        f"适用有效税负 {pct(cit.get('effective_rate'), 1)}；业务招待费调增 {money(cit.get('entertainment_add_back'))}，"
        f"罚款调增 {money(cit.get('fines_add_back'))}）",
        f"   应纳税费合计：{money(total)}",
    ]
    return lines


class OrchestratorNodes:
    def __init__(self, svc):
        self.svc = svc

    # ------------------------------------------------------------------ 1. load_memory
    @traced("load_memory")
    async def load_memory(self, state: TaxState) -> dict[str, Any]:
        tenant_id = state["tenant_id"]
        message = state.get("message", "") or ""
        db = self.svc.db
        own_enterprises = db.list_enterprises(tenant_id)
        identifiers = db.list_all_enterprise_identifiers()

        matched = None
        for ident in identifiers:
            keys = [ident.get("name") or "", ident.get("alias") or "", ident.get("taxpayer_id") or ""]
            if any(k and k in message for k in keys):
                matched = ident
                break

        enterprise = None
        access_denied = False
        if matched is not None:
            if matched["tenant_id"] != tenant_id:
                resolution = "not_found"
                access_denied = True
            else:
                enterprise = db.get_enterprise(tenant_id, matched["id"])
                resolution = "resolved" if enterprise else "not_found"
        elif len(own_enterprises) == 1:
            enterprise = own_enterprises[0]
            resolution = "resolved"
        elif len(own_enterprises) == 0:
            resolution = "not_found"
        else:
            resolution = "ambiguous"

        profile: dict[str, Any] = {}
        history: list[dict[str, Any]] = []
        memory: dict[str, Any] = {
            "layers": {
                "l1_graph_state": {"thread_id": state.get("thread_id"), "restored_from_checkpoint": bool(state.get("calc_result")),
                                   "note": "图内 State（含 checkpoint 恢复的中间结果）"},
                "l2_business_db": {"enterprise_resolved": resolution, "historical_filings_count": 0},
                "l3_taxpayer_profile": {"tags": [], "loaded": False},
            },
            "resolution": resolution,
            "access_denied": access_denied,
            "candidate_enterprises": [
                {"id": e["id"], "name": e["name"], "alias": e.get("alias")} for e in own_enterprises
            ],
        }
        if enterprise:
            profile = db.get_taxpayer_profile(tenant_id, enterprise["id"]) or {"tags": [], "notes": ""}
            history = db.get_historical_filings(tenant_id, enterprise["id"])
            memory["layers"]["l2_business_db"] = {
                "enterprise_id": enterprise["id"],
                "enterprise_name": enterprise["name"],
                "historical_filings_count": len(history),
                "historical_periods": [h["period"] for h in history],
            }
            memory["layers"]["l3_taxpayer_profile"] = {
                "loaded": True,
                "tags": profile.get("tags", []),
                "notes": profile.get("notes", ""),
            }
            msg = (
                f"三层记忆已加载：企业 {enterprise['name']}；历史申报 {len(history)} 条；"
                f"纳税人画像标签 {len(profile.get('tags', []))} 个（{ '、'.join(profile.get('tags', [])[:3]) }）"
            )
        elif access_denied:
            msg = "未在当前租户下匹配到可访问企业（多租户隔离生效，不泄露其他租户主体信息）"
        elif resolution == "ambiguous":
            msg = f"当前租户下有 {len(own_enterprises)} 家企业，消息中未指明企业主体"
        else:
            msg = "当前租户下没有可访问企业"

        return {
            "enterprise_id": enterprise["id"] if enterprise else None,
            "enterprise": enterprise or {},
            "enterprise_resolution": resolution,
            "access_denied": access_denied,
            "memory": memory,
            "taxpayer_profile": profile,
            "historical_filings": history,
            "started_at": state.get("started_at") or time.time(),
            "_event_message": msg,
            "_event_data": {"resolution": resolution, "enterprise_id": enterprise["id"] if enterprise else None},
        }

    # ------------------------------------------------------------------ 2. classify_intent
    @traced("classify_intent")
    async def classify_intent(self, state: TaxState) -> dict[str, Any]:
        result = self.svc.intent.predict(state.get("message", ""))
        label = INTENT_LABELS.get(result["intent"], result["intent"])
        return {
            "intent": result["intent"],
            "intent_confidence": result["confidence"],
            "intent_probs": result["probabilities"],
            "intent_latency_ms": result["latency_ms"],
            "intent_source": result["source"],
            "_event_message": f"识别意图：{label}（{result['intent']}），置信度 {result['confidence'] * 100:.1f}%，耗时 {result['latency_ms']:.2f} ms（{result['source']}）",
            "_event_data": {"intent": result["intent"], "confidence": result["confidence"], "latency_ms": result["latency_ms"]},
        }

    # ------------------------------------------------------------------ 3. plan_route
    @traced("plan_route")
    async def plan_route(self, state: TaxState) -> dict[str, Any]:
        intent = state.get("intent", "calc_and_file")
        resolution = state.get("enterprise_resolution", "not_found")
        if intent == "tax_qa":
            return {
                "route": "tax_qa",
                "needs_filing": False,
                "clarification_needed": False,
                "clarification_message": "",
                "plan": ["TaxQA 政策问答子图：混合检索 → 重排 → 抽取答复 → 依据校验 → 引用"],
                "_event_message": "路由到 TaxQA 政策问答子图（政策咨询不依赖企业主体）",
            }
        if resolution != "resolved":
            if state.get("access_denied"):
                msg = "未在您当前可访问的企业中找到匹配主体，请确认企业名称后重试。"
            elif resolution == "ambiguous":
                names = "、".join(e["name"] for e in state.get("memory", {}).get("candidate_enterprises", []))
                msg = f"请先明确要办理的企业主体，例如：{names}。"
            else:
                msg = "当前账号下没有可办理的企业，请联系管理员。"
            return {
                "route": "clarify",
                "needs_filing": False,
                "clarification_needed": True,
                "clarification_message": msg,
                "plan": ["缺少明确的企业主体，向用户澄清"],
                "_event_message": "企业主体未解析，路由到澄清响应",
            }
        needs_filing = intent in ("calc_and_file", "filing", "audit_check")
        if needs_filing:
            plan = [
                "Calculate 算税子图（Skills 按需加载 → 数据拉取 → Send 并发算税 → 校验）",
                "Filing 申报子图（生成申报表草稿 → 表间勾稽 → 打包）",
                "Audit 风控子图（FastMCP 检索 → 风险评分 → 条件回退/人工审批 → 幂等提交）",
            ]
        else:
            plan = ["Calculate 算税子图（Skills 按需加载 → 数据拉取 → Send 并发算税 → 校验）", "仅测算，不出表"]
        return {
            "route": "calculate",
            "needs_filing": needs_filing,
            "clarification_needed": False,
            "clarification_message": "",
            "plan": plan,
            "_event_message": f"执行计划：{' → '.join(['Calculate', 'Filing', 'Audit'] if needs_filing else ['Calculate'])}；"
            f"{'算税后生成申报表并走风控审批' if needs_filing else '仅做税费测算，不生成申报表'}",
        }

    # ------------------------------------------------------------------ 4. compose_response
    @traced("compose_response")
    async def compose_response(self, state: TaxState) -> dict[str, Any]:
        ent = state.get("enterprise") or {}
        intent = state.get("intent", "")
        route = state.get("route", "")
        started_at = state.get("started_at") or time.time()
        loopbacks = state.get("loopback_history", []) or []
        erp_fetch = clean_fetch(state.get("erp_fetch"))
        inv_fetch = clean_fetch(state.get("invoice_fetch"))
        degraded = max(erp_fetch.get("degrade_level") or 0, inv_fetch.get("degrade_level") or 0)

        enterprise_info = {
            "id": ent.get("id"),
            "name": ent.get("name"),
            "taxpayer_id": ent.get("taxpayer_id"),
            "industry": ent.get("industry"),
            "period": ent.get("tax_period"),
            "small_low_profit": ent.get("small_low_profit"),
            "employees": ent.get("employees"),
            "total_assets": ent.get("total_assets"),
            "vat_burden_warn": ent.get("vat_burden_warn"),
        }
        common: dict[str, Any] = {
            "thread_id": state.get("thread_id"),
            "enterprise": enterprise_info,
            "intent": {
                "code": intent,
                "label": INTENT_LABELS.get(intent, intent),
                "confidence": state.get("intent_confidence"),
                "latency_ms": state.get("intent_latency_ms"),
                "source": state.get("intent_source"),
            },
            "metrics": {
                "total_latency_ms": round((time.time() - started_at) * 1000, 1),
                "intent_latency_ms": state.get("intent_latency_ms"),
                "calc_round": state.get("calc_round", 1),
                "loopback_count": len(loopbacks),
                "data_degrade_level": degraded,
                "skill_tokens_saved_at_calc": (state.get("skill_metrics") or {}).get("tokens_saved_this_stage"),
            },
            "skills": {
                "loaded": state.get("loaded_skills", []),
                "catalog": [c["name"] for c in self.svc.skills.catalog()],
                "metrics": state.get("skill_metrics") or {},
            },
            "data_sources": {"erp": erp_fetch, "invoice": inv_fetch},
            "loopback_history": loopbacks,
            "recheck_applied": state.get("recheck_applied", []),
            "policy_evidence": state.get("policy_evidence", []),
            "disclaimer": DATA_DISCLAIMER,
        }

        # ---------------- 澄清 ----------------
        if route == "clarify" or state.get("clarification_needed"):
            msg = state.get("clarification_message") or "请补充企业主体信息。"
            response = {
                **common,
                "type": "clarification",
                "status": "needs_clarification",
                "title": "需要补充企业主体",
                "summary": msg,
                "message": msg,
                "candidates": state.get("memory", {}).get("candidate_enterprises", []),
                "answer_text": msg,
            }
            return {
                "response": response,
                "answer_text": msg,
                "status": "needs_clarification",
                "_event_message": "已生成澄清答复",
            }

        # ---------------- 政策问答 ----------------
        if route == "tax_qa":
            qa = {
                "answer": state.get("qa_answer", ""),
                "grounded": bool(state.get("qa_grounded")),
                "citations": state.get("qa_citations", []),
                "docs": [
                    {
                        "id": d.get("id"),
                        "title": d.get("title"),
                        "doc_no": d.get("doc_no"),
                        "rerank_score": d.get("rerank_score"),
                        "tags": d.get("tags", []),
                        "content": d.get("content", ""),
                    }
                    for d in state.get("qa_docs", [])
                ],
                "candidate_count": len(state.get("qa_candidates", [])),
                "caveat": state.get("qa_caveat", ""),
            }
            cite_lines = [
                f"- [{c['id']}] {c['title']}（{c['doc_no']}；有效期 {c['effective_from']} ~ {c['effective_to'] or '长期'}；{c['effective_status']}）"
                for c in qa["citations"]
            ]
            answer_text = (
                f"【政策问答】\n{qa['answer']}\n\n依据：\n" + ("\n".join(cite_lines) if cite_lines else "- 暂无可用依据")
                + f"\n\n说明：{qa['caveat']}"
            )
            response = {
                **common,
                "type": "tax_qa",
                "status": "completed",
                "title": "政策问答（可溯源引用）",
                "summary": qa["answer"],
                "qa": qa,
                "answer_text": answer_text,
            }
            return {
                "response": response,
                "answer_text": answer_text,
                "status": "completed",
                "_event_message": f"问答完成：引用 {len(qa['citations'])} 条政策依据，grounded={qa['grounded']}",
            }

        # ---------------- 仅测算 ----------------
        if not state.get("needs_filing"):
            lines = _build_tax_lines(state)
            answer_text = "\n".join(
                [f"【{ent.get('name')} · {ent.get('tax_period')} 税费测算（仅测算，未生成申报表）】"] + lines
                + [
                    f"风控回退：{len(loopbacks)} 次" if loopbacks else "风控回退：0 次",
                    "本次仅做税费测算，未生成申报表，也未调用任何提交接口。",
                    f"规则包按需加载：已加载 {len(state.get('loaded_skills', []))} 个；"
                    f"Calculate 阶段估算节省 ~{(state.get('skill_metrics') or {}).get('tokens_saved_this_stage', 0)} tokens。",
                    f"数据来源：ERP {erp_fetch.get('degrade_label')}；发票 {inv_fetch.get('degrade_label')}。",
                    f"说明：{DATA_DISCLAIMER}",
                ]
            )
            response = {
                **common,
                "type": "calculation",
                "status": "completed",
                "title": "税费测算结果（仅测算）",
                "summary": f"应纳税费合计 {money((state.get('calc_result') or {}).get('total_tax'))}："
                f"增值税 {money((state.get('vat_result') or {}).get('vat_payable'))}、"
                f"附加税费 {money((state.get('surtax_result') or {}).get('total'))}、"
                f"企业所得税 {money((state.get('cit_result') or {}).get('cit_payable'))}。",
                "tax_summary": tax_summary(state),
                "calc_result": state.get("calc_result", {}),
                "vat_result": state.get("vat_result", {}),
                "surtax_result": state.get("surtax_result", {}),
                "cit_result": state.get("cit_result", {}),
                "calc_checks": state.get("calc_checks", []),
                "calc_warnings": state.get("calc_warnings", []),
                "answer_text": answer_text,
            }
            return {
                "response": response,
                "answer_text": answer_text,
                "status": "completed",
                "_event_message": f"仅测算完成：合计应纳税费 {money((state.get('calc_result') or {}).get('total_tax'))}",
            }

        # ---------------- 算税 + 申报（含 HITL 结果） ----------------
        approval = state.get("approval") or {}
        submission = state.get("submission") or {}
        approved = approval.get("decision") == "approve"
        submitted = approved and submission.get("status") == "accepted"
        risks = state.get("risks", []) or []
        tax_lines = _build_tax_lines(state)
        loop_text: list[str] = []
        for item in loopbacks:
            loop_text.append(
                f"- 第 {item.get('index')} 次回退：{item.get('reason')}；动作：{item.get('action_label')}；"
                f"回退前增值税 {money((item.get('before') or {}).get('vat_payable'))}，"
                f"税负率 {pct((item.get('before') or {}).get('vat_burden'))}"
            )

        recon = state.get("reconciliation") or {}
        pkg = state.get("filing_package") or {}
        if submitted:
            status = "completed"
            rtype = "filing_submitted"
            title = "申报表已生成并通过人工审批，提交成功（演示）"
            head = f"【{ent.get('name')} · {ent.get('tax_period')} 季度税费测算与申报（演示）】"
            footer = [
                f"风控结果：风险等级 {state.get('risk_level')}，评分 {state.get('risk_score')}；风险项 {len(risks)} 个"
                + (f"（{'；'.join(r['title'] for r in risks)}）" if risks else "（无）"),
                f"人工审批：同意申报；审批人 {approval.get('approver')}；意见：{approval.get('comment') or '无'}；时间 {approval.get('decided_at')}",
                f"申报提交：受理回执 {submission.get('receipt_no')}；幂等键 `{submission.get('idempotency_key')}`"
                + ("（幂等重放：复用原回执，未重复提交）" if submission.get("idempotent_replay") else "（首次提交）"),
                f"申报包：{pkg.get('package_id')}（checksum {pkg.get('checksum')}，第 {pkg.get('round')} 轮计算）",
                f"表间勾稽：{recon.get('passed', 0)}/{recon.get('total', 0)} 通过",
            ]
            summary = (
                f"已生成申报表并通过人工审批，受理回执 {submission.get('receipt_no')}；"
                f"应纳税费合计 {money((state.get('calc_result') or {}).get('total_tax'))}。"
            )
        else:
            status = "rejected"
            rtype = "filing_rejected"
            title = "申报已驳回，未提交"
            head = f"【{ent.get('name')} · {ent.get('tax_period')} 季度税费测算（申报被驳回，未提交）】"
            footer = [
                f"人工审批：驳回；审批人 {approval.get('approver')}；驳回原因：{approval.get('comment') or '未填写'}",
                "系统未调用提交接口，未生成受理回执；可根据驳回意见修正后重新发起。",
                f"表间勾稽：{recon.get('passed', 0)}/{recon.get('total', 0)} 通过",
            ]
            summary = f"申报已被驳回（原因：{approval.get('comment') or '未填写'}），未调用提交接口。"

        parts = [head, *tax_lines]
        if loop_text:
            parts += ["", "风控回退记录：", *loop_text]
        parts += ["", *footer]
        parts += [
            f"规则包按需加载：共 {len(state.get('loaded_skills', []))} 个；"
            f"Calculate 阶段估算节省 ~{(state.get('skill_metrics') or {}).get('tokens_saved_this_stage', 0)} tokens。",
            f"数据来源：ERP {erp_fetch.get('degrade_label')}；发票 {inv_fetch.get('degrade_label')}。",
            f"说明：{DATA_DISCLAIMER}",
        ]
        answer_text = "\n".join(parts)

        response = {
            **common,
            "type": rtype,
            "status": status,
            "title": title,
            "summary": summary,
            "tax_summary": tax_summary(state),
            "calc_result": state.get("calc_result", {}),
            "vat_result": state.get("vat_result", {}),
            "surtax_result": state.get("surtax_result", {}),
            "cit_result": state.get("cit_result", {}),
            "calc_checks": state.get("calc_checks", []),
            "calc_warnings": state.get("calc_warnings", []),
            "vat_return": state.get("vat_return", {}),
            "cit_return": state.get("cit_return", {}),
            "reconciliation": recon,
            "filing_package": pkg,
            "risks": risks,
            "risk_score": state.get("risk_score"),
            "risk_level": state.get("risk_level"),
            "audit_metrics": state.get("audit_metrics", {}),
            "audit_plan": state.get("audit_plan", {}),
            "industry_benchmark": state.get("industry_benchmark", {}),
            "approval": approval,
            "submission": submission,
            "answer_text": answer_text,
        }
        return {
            "response": response,
            "answer_text": answer_text,
            "status": status,
            "_event_message": (
                f"完成：{summary}" if submitted else f"完成：{summary}"
            ),
        }
