"""TaxQA 政策问答子图（5 个节点）：混合检索 → 重排 → 抽取式答复 → 依据校验 → 引用。"""
from __future__ import annotations

from datetime import date
from typing import Any

from app.graph.state import TaxState
from app.graph.trace import traced
from app.utils import now_iso

QA_CAVEAT = (
    "本回答由本地政策知识库抽取生成（演示环境未接入大语言模型），仅用于展示混合检索与可溯源引用流程；"
    "请以现行有效税收法规原文及主管税务机关口径为准。"
)
QA_FALLBACK = "知识库中未检索到与该问题直接相关的政策依据。请补充更具体的政策关键词，或咨询主管税务机关、查阅官方政策原文。"
TODAY = date(2026, 12, 21)


class TaxQANodes:
    def __init__(self, svc):
        self.svc = svc

    @traced("retrieve_knowledge")
    async def retrieve_knowledge(self, state: TaxState) -> dict[str, Any]:
        query = state.get("message", "")
        async with self.svc.mcp.session() as client:
            r = await client.call_tool("search_policy_knowledge", {"query": query, "top_k": 8, "candidate_k": 10})
            res = r.data if hasattr(r, "data") else r
        candidates = res.get("results", []) if isinstance(res, dict) else []
        return {
            "qa_query": query,
            "qa_candidates": candidates,
            "_event_message": f"FastMCP 政策检索：BM25 + 本地哈希向量 + RRF 融合，召回候选 {len(candidates)} 篇",
            "_event_data": {"candidate_ids": [c.get("id") for c in candidates]},
        }

    @traced("rerank_docs")
    async def rerank_docs(self, state: TaxState) -> dict[str, Any]:
        query = state.get("qa_query") or state.get("message", "")
        docs = self.svc.retriever.rerank(query, state.get("qa_candidates", []), top_k=3)
        return {
            "qa_docs": docs,
            "_event_message": "重排后保留 top3："
            + "、".join(f"{d['id']}（{d['rerank_score']:.3f}）" for d in docs),
            "_event_data": {"doc_ids": [d["id"] for d in docs]},
        }

    @traced("compose_answer")
    async def compose_answer(self, state: TaxState) -> dict[str, Any]:
        query = state.get("qa_query") or state.get("message", "")
        docs = state.get("qa_docs", [])
        sentences = self.svc.retriever.extract_sentences(query, docs, max_sentences=3)
        if sentences:
            answer = "\n".join(f"{s['sentence']}【{s['doc_id']}】" for s in sentences)
        else:
            answer = ""
        return {
            "qa_sentences": sentences,
            "qa_answer": answer,
            "_event_message": (
                f"生成抽取式答复：选取 {len(sentences)} 段政策原文并标注引用（本地抽取，未调用 LLM）"
                if sentences
                else "未找到与问题直接匹配的政策句子，将返回无依据提示"
            ),
        }

    @traced("verify_grounding")
    async def verify_grounding(self, state: TaxState) -> dict[str, Any]:
        docs = state.get("qa_docs", [])
        sentences = state.get("qa_sentences", [])
        valid_ids = {d["id"] for d in docs}
        cited_ids = {s["doc_id"] for s in sentences}
        top_score = max((float(d.get("rerank_score", 0.0)) for d in docs), default=0.0)
        citations_valid = bool(cited_ids) and cited_ids.issubset(valid_ids)
        grounded = bool(sentences) and citations_valid and top_score >= 0.15
        if grounded:
            answer = state.get("qa_answer") or ""
            msg = f"依据校验通过：{len(sentences)} 段引用全部可溯源，最高重排得分 {top_score:.3f}"
        else:
            answer = QA_FALLBACK
            msg = f"依据不足（最高重排得分 {top_score:.3f}，有效引用 {len(cited_ids)} 条）→ 返回无依据提示，不编造答案"
        return {
            "qa_grounded": grounded,
            "qa_answer": answer,
            "qa_caveat": QA_CAVEAT,
            "_event_message": msg,
            "_event_data": {"grounded": grounded, "top_score": round(top_score, 4), "cited_ids": sorted(cited_ids)},
        }

    @traced("attach_citations")
    async def attach_citations(self, state: TaxState) -> dict[str, Any]:
        docs = {d["id"]: d for d in state.get("qa_docs", [])}
        cited_ids: list[str] = []
        if state.get("qa_grounded"):
            for s in state.get("qa_sentences", []):
                if s["doc_id"] not in cited_ids:
                    cited_ids.append(s["doc_id"])
        citations = []
        for cid in cited_ids:
            d = docs.get(cid)
            if not d:
                continue
            eff_from = d.get("effective_from") or ""
            eff_to = d.get("effective_to") or ""
            if eff_from and eff_from > TODAY.isoformat():
                status = "尚未生效"
            elif eff_to and eff_to < TODAY.isoformat():
                status = "已到期"
            else:
                status = "演示判断：现行有效"
            citations.append(
                {
                    "id": cid,
                    "title": d.get("title"),
                    "doc_no": d.get("doc_no"),
                    "effective_from": eff_from,
                    "effective_to": eff_to or "长期",
                    "effective_status": status,
                    "tags": d.get("tags", []),
                }
            )
        return {
            "qa_citations": citations,
            "_event_message": f"附加 {len(citations)} 条可溯源引用与免责声明（生成时间 {now_iso()}）",
            "_event_data": {"citation_ids": [c["id"] for c in citations]},
        }
