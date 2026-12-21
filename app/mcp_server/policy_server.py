"""FastMCP 只读政策/档案查询服务。

在 Audit 与 TaxQA 子图里通过 FastMCP 客户端调用（默认内存传输，无需单独起进程）。
所有工具都是只读查询，不提供任何写操作；企业档案、历史申报查询强制带 tenant_id 隔离。
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from fastmcp import FastMCP

from app.config import ROOT_DIR
from app.db import BusinessDB
from app.knowledge.hybrid_retriever import HybridRetriever


def build_policy_server(
    db_path: str | Path | None = None,
    policies_path: str | Path | None = None,
    fixtures_path: str | Path | None = None,
    name: str = "huishuitong-policy",
) -> FastMCP:
    db_path = Path(db_path or ROOT_DIR / "data" / "business.db")
    policies_path = Path(policies_path or ROOT_DIR / "data" / "policies.json")
    fixtures_path = Path(fixtures_path or ROOT_DIR / "data" / "fixtures.json")
    retriever = HybridRetriever(policies_path)
    benchmarks: dict[str, Any] = json.loads(fixtures_path.read_text(encoding="utf-8")).get("benchmarks", {})
    db = BusinessDB(db_path)

    mcp = FastMCP(
        name,
        instructions="慧税通只读政策与纳税人档案查询服务（演示）。所有工具只读，企业数据按 tenant_id 隔离。",
    )

    @mcp.tool(annotations={"readOnlyHint": True, "idempotentHint": True})
    def search_policy_knowledge(query: str, top_k: int = 3, candidate_k: int = 10) -> dict[str, Any]:
        """只读：在税收政策知识库中执行 BM25 + 本地向量混合检索并重排，返回带出处的政策片段。"""
        top_k = max(1, min(int(top_k), 8))
        results = retriever.search(query, top_k=top_k, candidate_k=candidate_k)
        return {
            "query": query,
            "results": [
                {
                    "id": r["id"],
                    "title": r["title"],
                    "doc_no": r["doc_no"],
                    "effective_from": r["effective_from"],
                    "effective_to": r["effective_to"],
                    "tags": r["tags"],
                    "content": r["content"],
                    "rerank_score": r["rerank_score"],
                    "rrf_score": r["rrf_score"],
                    "bm25_score": r["bm25_score"],
                    "dense_score": r["dense_score"],
                    "source": r["source"],
                }
                for r in results
            ],
            "retriever": retriever.hash_note,
            "disclaimer": retriever.disclaimer,
        }

    @mcp.tool(annotations={"readOnlyHint": True, "idempotentHint": True})
    def get_industry_benchmark(industry: str) -> dict[str, Any]:
        """只读：返回演示用行业增值税税负预警阈值与均值（合成数据）。"""
        data = benchmarks.get(industry)
        if not data:
            return {"found": False, "industry": industry, "message": "暂无该行业的演示基准数据"}
        return {"found": True, "industry": industry, **data}

    @mcp.tool(annotations={"readOnlyHint": True, "idempotentHint": True})
    def get_enterprise_profile(tenant_id: str, enterprise_id: str) -> dict[str, Any]:
        """只读：按 tenant_id + enterprise_id 查询企业基础信息与纳税人画像标签。"""
        ent = db.get_enterprise(tenant_id, enterprise_id)
        if not ent:
            return {"found": False}
        profile = db.get_taxpayer_profile(tenant_id, enterprise_id) or {"tags": [], "notes": ""}
        return {"found": True, "tenant_id": tenant_id, "enterprise": ent, "profile": profile}

    @mcp.tool(annotations={"readOnlyHint": True, "idempotentHint": True})
    def get_historical_filings(tenant_id: str, enterprise_id: str) -> dict[str, Any]:
        """只读：按 tenant_id + enterprise_id 查询历史申报记录。"""
        if not db.get_enterprise(tenant_id, enterprise_id):
            return {"found": False, "filings": []}
        filings = db.get_historical_filings(tenant_id, enterprise_id)
        return {"found": True, "filings": filings}

    return mcp


def main() -> None:  # pragma: no cover - 可选独立启动
    import sys

    server = build_policy_server()
    transport = sys.argv[1] if len(sys.argv) > 1 else "stdio"
    if transport == "http":
        server.run(transport="http", host="127.0.0.1", port=8100)
    else:
        server.run(transport="stdio")


if __name__ == "__main__":  # pragma: no cover
    main()
