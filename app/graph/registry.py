"""28 个业务节点的注册表（4 个 Orchestrator 编排节点 + 4 张子图 24 个节点）。

注意：父图里还有 4 个子图挂载点（calculate / filing / audit / tax_qa），它们是子图入口，
不计入“28 个业务节点”。UI 与 /api/meta 都直接读取本注册表。
"""
from __future__ import annotations

from typing import Any

NODE_GROUPS: list[dict[str, Any]] = [
    {
        "id": "orchestrator",
        "name": "Orchestrator 总控",
        "tagline": "毫秒分流 · 三层记忆 · 结果组装",
        "nodes": [
            {"id": "load_memory", "label": "记忆加载", "desc": "三层记忆加载 + 多租户校验"},
            {"id": "classify_intent", "label": "意图路由", "desc": "轻量意图模型识别复合意图"},
            {"id": "plan_route", "label": "任务规划", "desc": "按意图路由子图并下发执行计划"},
            {"id": "compose_response", "label": "响应组装", "desc": "汇总结果、生成可读答复与免责声明"},
        ],
    },
    {
        "id": "calculate",
        "name": "Calculate 算税子图",
        "tagline": "Skills 渐进披露 · Send 并发 · 确定性公式",
        "nodes": [
            {"id": "load_skill_packs", "label": "按需加载规则包", "desc": "Agent Skills 渐进式披露"},
            {"id": "fetch_erp", "label": "拉取 ERP 数据", "desc": "httpx 异步 + 四级降级"},
            {"id": "fetch_invoice", "label": "拉取发票数据", "desc": "httpx 异步 + 四级降级"},
            {"id": "merge_data", "label": "数据合并校验", "desc": "口径统一 + 发票汇总"},
            {"id": "calc_vat", "label": "增值税测算", "desc": "Send 并行分支 A"},
            {"id": "calc_cit", "label": "企业所得税预计算", "desc": "Send 并行分支 B"},
            {"id": "calc_surtax", "label": "附加税与所得税汇合", "desc": "Join：附加税费 + 税金及附加扣除"},
            {"id": "verify_calc", "label": "计算结果校验", "desc": "确定性校验与勾稽自查"},
        ],
    },
    {
        "id": "filing",
        "name": "Filing 申报子图",
        "tagline": "草稿生成 · 表间勾稽 · 申报包",
        "nodes": [
            {"id": "prepare_returns", "label": "申报表准备", "desc": "表头、税款所属期、草稿初始化"},
            {"id": "fill_vat_return", "label": "填充增值税申报表", "desc": "主表与附加税费行次"},
            {"id": "fill_cit_return", "label": "填充企业所得税申报表", "desc": "A 类预缴简表"},
            {"id": "reconcile_returns", "label": "表间勾稽校验", "desc": "8 项表间 / 表内勾稽检查"},
            {"id": "package_returns", "label": "申报表打包", "desc": "生成摘要与校验和"},
        ],
    },
    {
        "id": "audit",
        "name": "Audit 风控子图",
        "tagline": "FastMCP 只读检索 · 条件回退 · HITL · 幂等提交",
        "nodes": [
            {"id": "audit_plan", "label": "风控计划", "desc": "加载风控规则包、确定核查项"},
            {"id": "retrieve_policy", "label": "政策与档案检索", "desc": "FastMCP 只读工具 + 混合检索"},
            {"id": "check_metrics", "label": "风险指标计算", "desc": "税负率、进项转出、数据降级"},
            {"id": "risk_decision", "label": "风险决策", "desc": "条件边：循环回退 or 转人工"},
            {"id": "approval_gate", "label": "人工审批挂起", "desc": "interrupt() + 持久化断点"},
            {"id": "submit_filing", "label": "幂等提交申报", "desc": "幂等键写接口 + 受理回执"},
        ],
    },
    {
        "id": "tax_qa",
        "name": "TaxQA 政策问答子图",
        "tagline": "混合检索 · 重排 · 可溯源引用",
        "nodes": [
            {"id": "retrieve_knowledge", "label": "政策知识检索", "desc": "FastMCP 混合检索（BM25 + 本地向量）"},
            {"id": "rerank_docs", "label": "重排与筛选", "desc": "RRF + 特征重排"},
            {"id": "compose_answer", "label": "抽取式答案生成", "desc": "知识库句子抽取（未接 LLM）"},
            {"id": "verify_grounding", "label": "依据校验", "desc": "引用与支撑度校验"},
            {"id": "attach_citations", "label": "引用与免责声明", "desc": "政策出处、有效期、声明"},
        ],
    },
]

NODE_INDEX: dict[str, dict[str, Any]] = {}
for _group in NODE_GROUPS:
    for _i, _node in enumerate(_group["nodes"]):
        NODE_INDEX[_node["id"]] = {**_node, "group": _group["id"], "group_name": _group["name"], "order": _i}

TOTAL_NODES = len(NODE_INDEX)

INTENT_LABELS = {
    "tax_qa": "政策问答",
    "calculate": "算税测算",
    "calc_and_file": "算税 + 生成申报表",
    "filing": "生成申报表",
    "audit_check": "税务风控检查",
}

STATUS_LABELS = {
    "running": "执行中",
    "waiting_approval": "待人工审批",
    "completed": "已完成",
    "rejected": "已驳回",
    "needs_clarification": "待澄清",
    "failed": "执行失败",
}

DECISION_LABELS = {"approve": "同意申报", "reject": "驳回"}


def pipeline_meta() -> dict[str, Any]:
    return {"total_nodes": TOTAL_NODES, "groups": NODE_GROUPS, "intent_labels": INTENT_LABELS, "status_labels": STATUS_LABELS}
