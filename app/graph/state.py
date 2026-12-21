"""图状态定义：所有子图共享同一个 TaxState（演示规模下便于子图读写与持久化）。"""
from __future__ import annotations

from typing import Any, TypedDict


class TaxState(TypedDict, total=False):
    # ---- 输入与身份 ----
    tenant_id: str
    user_id: str
    thread_id: str
    message: str
    requested_period: str

    # ---- Orchestrator ----
    enterprise_id: str | None
    enterprise: dict[str, Any]
    enterprise_resolution: str  # resolved | ambiguous | not_found
    access_denied: bool
    memory: dict[str, Any]
    taxpayer_profile: dict[str, Any]
    historical_filings: list[dict[str, Any]]
    intent: str
    intent_confidence: float
    intent_probs: dict[str, float]
    intent_latency_ms: float
    intent_source: str
    route: str  # calculate | tax_qa | clarify
    needs_filing: bool
    plan: list[str]
    clarification_needed: bool
    clarification_message: str
    started_at: float

    # ---- Calculate ----
    loaded_skills: list[str]
    skill_packs: dict[str, Any]
    skill_metrics: dict[str, Any]
    erp_data: dict[str, Any]
    erp_fetch: dict[str, Any]
    invoice_data: dict[str, Any]
    invoice_fetch: dict[str, Any]
    financials: dict[str, Any]
    vat_result: dict[str, Any]
    cit_result: dict[str, Any]
    surtax_result: dict[str, Any]
    calc_result: dict[str, Any]
    calc_round: int
    recheck_flags: list[str]
    recheck_applied: list[dict[str, Any]]
    calc_warnings: list[str]
    calc_errors: list[str]
    calc_checks: list[dict[str, Any]]

    # ---- Filing ----
    filing_meta: dict[str, Any]
    vat_return: dict[str, Any]
    cit_return: dict[str, Any]
    reconciliation: dict[str, Any]
    filing_package: dict[str, Any]

    # ---- Audit ----
    audit_plan: dict[str, Any]
    industry_benchmark: dict[str, Any]
    policy_evidence: list[dict[str, Any]]
    audit_mcp_tools: list[str]
    historical_from_mcp: list[dict[str, Any]]
    audit_metrics: dict[str, Any]
    risks: list[dict[str, Any]]
    risk_score: int
    risk_level: str
    audit_retry_count: int
    loopback_history: list[dict[str, Any]]
    risk_decision: str  # loopback | human
    approval_payload: dict[str, Any]
    approval: dict[str, Any]
    submission: dict[str, Any]

    # ---- TaxQA ----
    qa_query: str
    qa_candidates: list[dict[str, Any]]
    qa_docs: list[dict[str, Any]]
    qa_sentences: list[dict[str, Any]]
    qa_answer: str
    qa_grounded: bool
    qa_citations: list[dict[str, Any]]
    qa_caveat: str

    # ---- 输出 ----
    response: dict[str, Any]
    answer_text: str
    status: str  # completed | rejected | needs_clarification
