"""执行事件总线：节点事件落库 + 向同租户 SSE 订阅者实时广播。"""
from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import Any

from app.db import BusinessDB
from app.utils import now_iso


class EventBus:
    def __init__(self, db: BusinessDB):
        self.db = db
        self._subscribers: dict[str, set[asyncio.Queue]] = defaultdict(set)

    def subscribe(self, tenant_id: str, maxsize: int = 2000) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=maxsize)
        self._subscribers[tenant_id].add(q)
        return q

    def unsubscribe(self, tenant_id: str, q: asyncio.Queue) -> None:
        subs = self._subscribers.get(tenant_id)
        if subs and q in subs:
            subs.discard(q)
            if not subs:
                self._subscribers.pop(tenant_id, None)

    def subscriber_count(self, tenant_id: str) -> int:
        return len(self._subscribers.get(tenant_id, ()))

    async def publish(self, tenant_id: str, event: dict[str, Any]) -> dict[str, Any]:
        payload = dict(event)
        payload.setdefault("ts", now_iso())
        payload.setdefault("type", "info")
        try:
            payload["id"] = self.db.add_event(tenant_id, payload)
        except Exception:
            payload.setdefault("id", 0)
        for q in list(self._subscribers.get(tenant_id, ())):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                pass
        return payload
