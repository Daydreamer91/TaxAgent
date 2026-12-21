"""服务容器：把 DB、事件总线、意图模型、技能、FastMCP、上游数据源、幂等提交服务组装到一起。"""
from __future__ import annotations

import json
import sqlite3
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator

from fastmcp import Client, FastMCP

from app.config import Settings
from app.db import BusinessDB
from app.events import EventBus
from app.integrations.data_client import DataSourceClient, UpstreamSimulator
from app.intent.classifier import IntentClassifier
from app.knowledge.hybrid_retriever import HybridRetriever
from app.mcp_server.policy_server import build_policy_server
from app.skills.registry import SkillRegistry
from app.utils import now_iso, sha256_hex

import uuid


class MCPPolicyClient:
    """FastMCP 客户端封装：每次调用建立一个 in-memory MCP 会话。"""

    def __init__(self, server: FastMCP):
        self.server = server

    @asynccontextmanager
    async def session(self) -> AsyncIterator[Client]:
        async with Client(self.server) as client:
            yield client

    async def call(self, tool: str, arguments: dict[str, Any] | None = None) -> Any:
        async with self.session() as client:
            result = await client.call_tool(tool, arguments or {})
            if getattr(result, "is_error", False):
                raise RuntimeError(f"MCP tool {tool} failed: {getattr(result, 'content', '')}")
            return result.data


class SubmissionService:
    """带幂等键的正式申报提交（演示模拟电子税务局回执）。"""

    def __init__(self, db: BusinessDB):
        self.db = db

    @staticmethod
    def build_key(*, tenant_id: str, enterprise_id: str, tax_period: str, package_checksum: str) -> str:
        return "idem_" + sha256_hex(f"{tenant_id}|{enterprise_id}|{tax_period}|{package_checksum}")[:32]

    def submit(
        self,
        *,
        tenant_id: str,
        thread_id: str | None,
        enterprise_id: str,
        tax_period: str,
        package_checksum: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        idem_key = self.build_key(
            tenant_id=tenant_id, enterprise_id=enterprise_id, tax_period=tax_period, package_checksum=package_checksum
        )
        existing = self.db.get_submission(idem_key)
        if existing:
            response = dict(existing["response"])
            response["idempotent_replay"] = True
            response["reused_at"] = now_iso()
            return response

        response = {
            "status": "accepted",
            "receipt_no": f"SB-{tax_period}-{uuid.uuid4().hex[:8].upper()}",
            "idempotency_key": idem_key,
            "submitted_at": now_iso(),
            "idempotent_replay": False,
            "package_checksum": package_checksum,
            "enterprise_id": enterprise_id,
            "tax_period": tax_period,
            "channel": "电子税务局（演示模拟）",
            "note": "演示环境不会向真实税务机关发送数据",
        }
        request_hash = sha256_hex(json.dumps(payload or {}, ensure_ascii=False, sort_keys=True))[:32]
        try:
            self.db.insert_submission(
                {
                    "idempotency_key": idem_key,
                    "tenant_id": tenant_id,
                    "thread_id": thread_id,
                    "enterprise_id": enterprise_id,
                    "tax_period": tax_period,
                    "package_checksum": package_checksum,
                    "request_hash": request_hash,
                    "receipt_no": response["receipt_no"],
                    "status": "accepted",
                    "response": response,
                    "created_at": response["submitted_at"],
                }
            )
        except sqlite3.IntegrityError:
            # 并发下同一幂等键已被另一个请求写入：直接复用已落库结果
            existing = self.db.get_submission(idem_key)
            if existing:
                response = dict(existing["response"])
                response["idempotent_replay"] = True
                response["reused_at"] = now_iso()
                return response
            raise
        return response


@dataclass
class Services:
    settings: Settings
    db: BusinessDB
    events: EventBus
    intent: IntentClassifier
    skills: SkillRegistry
    retriever: HybridRetriever
    mcp_server: FastMCP
    mcp: MCPPolicyClient
    simulator: UpstreamSimulator
    data_client: DataSourceClient
    submissions: SubmissionService
    fixtures: dict[str, Any]


def build_services(settings: Settings | None = None) -> Services:
    settings = settings or Settings.from_env()
    settings.storage_dir.mkdir(parents=True, exist_ok=True)
    fixtures = json.loads(settings.fixtures_path.read_text(encoding="utf-8"))
    db = BusinessDB(settings.business_db_path)
    if not db.is_seeded():
        db.seed(fixtures)
    # 老库升级：补齐 fixtures 里新增的角色账号（如主管），不重置已有密码
    db.ensure_fixture_users(fixtures.get("users", []))
    events = EventBus(db)
    intent = IntentClassifier.load_or_train(settings.intent_model_path)
    skills = SkillRegistry(settings.skills_dir)
    retriever = HybridRetriever(settings.policies_path)
    mcp_server = build_policy_server(
        db_path=settings.business_db_path, policies_path=settings.policies_path, fixtures_path=settings.fixtures_path
    )
    mcp = MCPPolicyClient(mcp_server)
    simulator = UpstreamSimulator(fixtures, db)
    data_client = DataSourceClient(db=db, simulator=simulator)
    submissions = SubmissionService(db)
    return Services(
        settings=settings,
        db=db,
        events=events,
        intent=intent,
        skills=skills,
        retriever=retriever,
        mcp_server=mcp_server,
        mcp=mcp,
        simulator=simulator,
        data_client=data_client,
        submissions=submissions,
        fixtures=fixtures,
    )
