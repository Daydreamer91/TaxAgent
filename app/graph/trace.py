"""节点追踪装饰器：统一发出 node_start / node_end 事件（SSE + 落库）。"""
from __future__ import annotations

import functools
import time
from typing import Any, Awaitable, Callable

from langgraph.errors import GraphBubbleUp

from app.graph.registry import NODE_INDEX
from app.utils import now_iso

NodeFn = Callable[[Any, dict[str, Any]], Awaitable[dict[str, Any] | None]]


def traced(node_id: str):
    meta = NODE_INDEX[node_id]

    def decorator(fn: NodeFn):
        @functools.wraps(fn)
        async def wrapper(self, state: dict[str, Any]):
            started = time.perf_counter()
            thread_id = state.get("thread_id")
            tenant_id = state.get("tenant_id")
            await self.svc.events.publish(
                tenant_id,
                {
                    "type": "node_start",
                    "thread_id": thread_id,
                    "node": node_id,
                    "subgraph": meta["group"],
                    "phase": "start",
                    "label": meta["label"],
                    "message": meta["desc"],
                    "ts": now_iso(),
                },
            )
            try:
                update = await fn(self, state)
                update = dict(update or {})
                message = update.pop("_event_message", f"{meta['label']}完成")
                data = update.pop("_event_data", None)
                await self.svc.events.publish(
                    tenant_id,
                    {
                        "type": "node_end",
                        "thread_id": thread_id,
                        "node": node_id,
                        "subgraph": meta["group"],
                        "phase": "end",
                        "label": meta["label"],
                        "message": message,
                        "data": data or {},
                        "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
                        "ts": now_iso(),
                    },
                )
                return update
            except GraphBubbleUp:
                # interrupt() 挂起：不发 node_end，等待人工恢复
                raise
            except Exception as exc:  # noqa: BLE001
                await self.svc.events.publish(
                    tenant_id,
                    {
                        "type": "node_end",
                        "thread_id": thread_id,
                        "node": node_id,
                        "subgraph": meta["group"],
                        "phase": "error",
                        "label": meta["label"],
                        "message": f"节点异常：{type(exc).__name__}: {exc}",
                        "data": {"error": str(exc)},
                        "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
                        "ts": now_iso(),
                    },
                )
                raise

        return wrapper

    return decorator
