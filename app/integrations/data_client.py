"""ERP / 发票系统数据拉取：httpx 异步 + 四级降级（重试 → 备用源 → 缓存 → 关键字兜底）。

说明：
- 演示用 httpx.MockTransport 模拟两个上游系统的 HTTP 响应与故障（503 / 超时），
  但请求构造、状态码处理、重试与降级逻辑都走真实 httpx.AsyncClient 管线。
- 生产只需把 transport 换成真实 base_url / 鉴权即可。
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime
from typing import Any

import httpx

from app.db import BusinessDB
from app.utils import CST, now_iso

DEGRADE_LABELS = {
    0: "主源首次成功",
    1: "重试 / 备用源",
    2: "缓存快照",
    3: "关键字兜底",
}
DEGRADE_CONFIDENCE = {0: 1.0, 1: 0.95, 2: 0.78, 3: 0.55}


class DataSourceUnavailable(RuntimeError):
    pass


class UpstreamSimulator:
    """模拟上游 ERP / 发票系统的 HTTP 服务器。"""

    def __init__(self, fixtures: dict[str, Any], business_db: BusinessDB | None = None):
        self.business_db = business_db
        self.profiles: dict[str, dict[str, Any]] = {}
        ent_tenant = {e["id"]: e["tenant_id"] for e in fixtures.get("enterprises", [])}
        for eid, fin in fixtures.get("financials", {}).items():
            self.profiles[eid] = {
                "tenant_id": ent_tenant.get(eid),
                "faults": fin.get("faults", {}),
                "data": {"erp": fin.get("erp", {}), "invoice": fin.get("invoice", {})},
                "keyword": fin.get("keyword", {}),
            }

    def keyword_fallback(self, enterprise_id: str, source: str) -> dict[str, Any] | None:
        prof = self.profiles.get(enterprise_id)
        if not prof:
            return None
        kw = prof.get("keyword", {}).get(source)
        return dict(kw) if kw else None

    @staticmethod
    def _mode_for(profile: dict[str, Any], source: str, endpoint: str) -> str:
        return profile.get("faults", {}).get(source, {}).get(endpoint, "ok")

    def handle(self, request: httpx.Request) -> httpx.Response:
        # path: /primary/{source}/{enterprise_id} or /backup/{source}/{enterprise_id}
        parts = [p for p in request.url.path.split("/") if p]
        if len(parts) != 3 or parts[0] not in ("primary", "backup"):
            return httpx.Response(404, json={"error": "not_found"})
        endpoint, source, enterprise_id = parts
        tenant_id = request.url.params.get("tenant_id", "")
        attempt = int(request.headers.get("x-attempt", "1"))
        profile = self.profiles.get(enterprise_id)
        if not profile or profile.get("tenant_id") != tenant_id:
            return httpx.Response(404, json={"error": "enterprise_not_found"})
        if source not in ("erp", "invoice"):
            return httpx.Response(400, json={"error": "unknown_source"})
        mode = self._mode_for(profile, source, endpoint)
        if mode == "timeout":
            raise httpx.ReadTimeout("simulated upstream timeout", request=request)
        if mode == "always_fail":
            return httpx.Response(503, json={"error": "service_unavailable"})
        if mode == "fail_once":
            if endpoint == "primary" and attempt == 1:
                return httpx.Response(503, json={"error": "transient_failure_try_again"})
            if endpoint == "backup":
                return httpx.Response(503, json={"error": "backup_not_configured"})
        if mode != "ok":
            return httpx.Response(500, json={"error": f"unknown_mode_{mode}"})
        return httpx.Response(
            200,
            json={"data": profile["data"][source], "served_by": f"{endpoint}:{source}", "served_at": now_iso()},
        )


class DataSourceClient:
    def __init__(
        self,
        *,
        db: BusinessDB,
        simulator: UpstreamSimulator,
        max_attempts: int = 2,
        retry_delay: float = 0.01,
        cache_enabled: bool = True,
    ):
        self.db = db
        self.simulator = simulator
        self.max_attempts = max(1, max_attempts)
        self.retry_delay = retry_delay
        self.cache_enabled = cache_enabled

    async def fetch(
        self,
        *,
        source: str,
        tenant_id: str,
        enterprise_id: str,
        period: str,
        allow_cache: bool = True,
    ) -> dict[str, Any]:
        assert source in ("erp", "invoice")
        t0 = time.perf_counter()
        path: list[str] = []
        attempts_used = 0

        transport = httpx.MockTransport(self.simulator.handle)
        async with httpx.AsyncClient(transport=transport, base_url="http://upstream.internal", timeout=0.5) as client:
            # 第 1 级：主源 + 重试
            for attempt in range(1, self.max_attempts + 1):
                attempts_used += 1
                try:
                    resp = await client.get(
                        f"/primary/{source}/{enterprise_id}",
                        params={"tenant_id": tenant_id, "period": period},
                        headers={"X-Attempt": str(attempt)},
                    )
                    resp.raise_for_status()
                    data = resp.json()["data"]
                    path.append(f"主源 第{attempt}次 → 200 OK")
                    return self._result(data, "primary", 0, attempts_used, path, t0)
                except httpx.TimeoutException:
                    path.append(f"主源 第{attempt}次 → 超时")
                except httpx.HTTPStatusError as exc:
                    path.append(f"主源 第{attempt}次 → HTTP {exc.response.status_code}")
                except httpx.HTTPError as exc:
                    path.append(f"主源 第{attempt}次 → {type(exc).__name__}")
                if attempt < self.max_attempts:
                    await asyncio.sleep(self.retry_delay * attempt)

            # 第 2 级：备用源
            attempts_used += 1
            try:
                resp = await client.get(
                    f"/backup/{source}/{enterprise_id}",
                    params={"tenant_id": tenant_id, "period": period},
                    headers={"X-Attempt": "1"},
                )
                resp.raise_for_status()
                data = resp.json()["data"]
                path.append("备用源 → 200 OK")
                return self._result(data, "backup", 1, attempts_used, path, t0)
            except httpx.TimeoutException:
                path.append("备用源 → 超时")
            except httpx.HTTPStatusError as exc:
                path.append(f"备用源 → HTTP {exc.response.status_code}")
            except httpx.HTTPError as exc:
                path.append(f"备用源 → {type(exc).__name__}")

        # 第 3 级：缓存快照
        if self.cache_enabled and allow_cache:
            cached = self.db.get_upstream_cache(tenant_id, enterprise_id, period, source)
            if cached:
                path.append("缓存快照 → 命中")
                res = self._result(cached["payload"], "cache", 2, attempts_used, path, t0)
                res["cached_at"] = cached.get("cached_at")
                return res
            path.append("缓存快照 → 未命中")

        # 第 4 级：关键字兜底（从最小摘要字段恢复可算税数据）
        kw = self.simulator.keyword_fallback(enterprise_id, source)
        if kw:
            path.append("关键字兜底 → 使用摘要字段")
            return self._result(kw, "keyword_fallback", 3, attempts_used, path, t0)

        raise DataSourceUnavailable(f"{source} 数据源四级降级均失败: {' | '.join(path)}")

    @staticmethod
    def _result(data: dict[str, Any], source_used: str, degrade_level: int, attempts: int, path: list[str], t0: float) -> dict[str, Any]:
        return {
            "data": data,
            "source_used": source_used,
            "degrade_level": degrade_level,
            "degrade_label": DEGRADE_LABELS[degrade_level],
            "confidence": DEGRADE_CONFIDENCE[degrade_level],
            "attempts": attempts,
            "path": path,
            "latency_ms": round((time.perf_counter() - t0) * 1000, 2),
            "fetched_at": datetime.now(CST).isoformat(timespec="seconds"),
        }
