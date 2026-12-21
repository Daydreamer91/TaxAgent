"""LangGraph 状态图装配：1 个总控 + 4 张子图（共 28 个业务节点）。"""
from __future__ import annotations

from typing import Any

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from app.graph.audit_subgraph import AuditNodes
from app.graph.calc_subgraph import CalculateNodes
from app.graph.filing_subgraph import FilingNodes
from app.graph.orchestrator import OrchestratorNodes
from app.graph.qa_subgraph import TaxQANodes
from app.graph.registry import NODE_GROUPS, NODE_INDEX, TOTAL_NODES
from app.graph.state import TaxState

CALC_NODES = ["load_skill_packs", "fetch_erp", "fetch_invoice", "merge_data", "calc_vat", "calc_cit", "calc_surtax", "verify_calc"]
FILING_NODES = ["prepare_returns", "fill_vat_return", "fill_cit_return", "reconcile_returns", "package_returns"]
AUDIT_NODES = ["audit_plan", "retrieve_policy", "check_metrics", "risk_decision", "approval_gate", "submit_filing"]
QA_NODES = ["retrieve_knowledge", "rerank_docs", "compose_answer", "verify_grounding", "attach_citations"]


def build_calculate_subgraph(svc) -> Any:
    nodes = CalculateNodes(svc)
    g = StateGraph(TaxState)
    for name in CALC_NODES:
        g.add_node(name, getattr(nodes, name))
    g.add_edge(START, "load_skill_packs")
    g.add_edge("load_skill_packs", "fetch_erp")
    g.add_edge("fetch_erp", "fetch_invoice")
    g.add_edge("fetch_invoice", "merge_data")

    def fanout(state: TaxState) -> list[Send]:
        # LangGraph Send 原语：同时派发增值税与企业所得税两个并行分支
        return [Send("calc_vat", state), Send("calc_cit", state)]

    g.add_conditional_edges("merge_data", fanout)
    g.add_edge(["calc_vat", "calc_cit"], "calc_surtax")  # join：等待两个并行分支都完成
    g.add_edge("calc_surtax", "verify_calc")
    g.add_edge("verify_calc", END)
    return g.compile()


def build_filing_subgraph(svc) -> Any:
    nodes = FilingNodes(svc)
    g = StateGraph(TaxState)
    for name in FILING_NODES:
        g.add_node(name, getattr(nodes, name))
    g.add_edge(START, "prepare_returns")
    g.add_edge("prepare_returns", "fill_vat_return")
    g.add_edge("fill_vat_return", "fill_cit_return")
    g.add_edge("fill_cit_return", "reconcile_returns")
    g.add_edge("reconcile_returns", "package_returns")
    g.add_edge("package_returns", END)
    return g.compile()


def build_audit_subgraph(svc) -> Any:
    nodes = AuditNodes(svc)
    g = StateGraph(TaxState)
    for name in AUDIT_NODES:
        g.add_node(name, getattr(nodes, name))
    g.add_edge(START, "audit_plan")
    g.add_edge("audit_plan", "retrieve_policy")
    g.add_edge("retrieve_policy", "check_metrics")
    g.add_edge("check_metrics", "risk_decision")
    g.add_conditional_edges(
        "risk_decision",
        lambda s: "approval_gate" if s.get("risk_decision") == "human" else "done",
        {"approval_gate": "approval_gate", "done": END},
    )
    g.add_conditional_edges(
        "approval_gate",
        lambda s: "submit_filing" if (s.get("approval") or {}).get("decision") == "approve" else "done",
        {"submit_filing": "submit_filing", "done": END},
    )
    g.add_edge("submit_filing", END)
    return g.compile()


def build_qa_subgraph(svc) -> Any:
    nodes = TaxQANodes(svc)
    g = StateGraph(TaxState)
    for name in QA_NODES:
        g.add_node(name, getattr(nodes, name))
    g.add_edge(START, "retrieve_knowledge")
    g.add_edge("retrieve_knowledge", "rerank_docs")
    g.add_edge("rerank_docs", "compose_answer")
    g.add_edge("compose_answer", "verify_grounding")
    g.add_edge("verify_grounding", "attach_citations")
    g.add_edge("attach_citations", END)
    return g.compile()


# ---------------------------------------------------------------------- parent routing
def route_after_plan(state: TaxState) -> str:
    if state.get("clarification_needed"):
        return "clarify"
    if state.get("route") == "tax_qa":
        return "tax_qa"
    return "calculate"


def route_after_calculate(state: TaxState) -> str:
    if state.get("needs_filing") and state.get("enterprise_resolution") == "resolved":
        return "filing"
    return "compose_response"


def route_after_audit(state: TaxState) -> str:
    # 条件边：风控判定 loopback 时循环回退到 Calculate，否则进入响应组装
    if state.get("risk_decision") == "loopback":
        return "calculate"
    return "compose_response"


def build_graph(svc, checkpointer: Any = None) -> Any:
    if TOTAL_NODES != 28:  # 防止后续改动破坏 28 节点契约
        raise RuntimeError(f"节点注册表应为 28 个业务节点，当前 {TOTAL_NODES}")
    orch = OrchestratorNodes(svc)
    g = StateGraph(TaxState)
    for name in ("load_memory", "classify_intent", "plan_route", "compose_response"):
        g.add_node(name, getattr(orch, name))
    g.add_node("calculate", build_calculate_subgraph(svc))
    g.add_node("filing", build_filing_subgraph(svc))
    g.add_node("audit", build_audit_subgraph(svc))
    g.add_node("tax_qa", build_qa_subgraph(svc))

    g.add_edge(START, "load_memory")
    g.add_edge("load_memory", "classify_intent")
    g.add_edge("classify_intent", "plan_route")
    g.add_conditional_edges(
        "plan_route",
        route_after_plan,
        {"calculate": "calculate", "tax_qa": "tax_qa", "clarify": "compose_response"},
    )
    g.add_conditional_edges(
        "calculate",
        route_after_calculate,
        {"filing": "filing", "compose_response": "compose_response"},
    )
    g.add_edge("filing", "audit")
    g.add_conditional_edges(
        "audit",
        route_after_audit,
        {"calculate": "calculate", "compose_response": "compose_response"},
    )
    g.add_edge("tax_qa", "compose_response")
    g.add_edge("compose_response", END)
    return g.compile(checkpointer=checkpointer)


def graph_structure() -> dict[str, Any]:
    """供 UI / 文档使用的结构描述。"""
    return {
        "total_nodes": TOTAL_NODES,
        "own_nodes": sum(len(g["nodes"]) for g in NODE_GROUPS),
        "mount_points": ["calculate", "filing", "audit", "tax_qa"],
        "groups": NODE_GROUPS,
    }
