"""FastAPI 入口：JWT 认证、多租户隔离、对话/审批 API、SSE 实时事件与前端静态页。"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any, Literal

import jwt as pyjwt
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.types import Command
from pydantic import BaseModel, Field

from app.config import Settings
from app.domain.invoice_ingest import (
    InvoiceParseError,
    InvoiceValidationError,
    UnsupportedInvoiceFormat,
    calculate_standalone_invoices,
    normalize_invoices,
    normalize_invoices_with_meta,
    parse_invoice_file,
    summarize_uploaded,
)
from app.graph.builder import build_graph, graph_structure
from app.graph.registry import pipeline_meta
from app.rbac import (
    PERMISSION_LABELS,
    has_permission,
    normalize_role,
    permissions_for,
    role_catalog,
    role_label,
)
from app.security import create_access_token, decode_access_token, verify_password
from app.services import Services, build_services
from app.utils import now_iso

logger = logging.getLogger("taxagent")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

THREAD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
bearer_scheme = HTTPBearer(auto_error=False)


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    thread_id: str | None = Field(default=None, max_length=64)
    period: str | None = Field(default=None, max_length=16)


class ApprovalRequest(BaseModel):
    decision: Literal["approve", "reject"]
    comment: str = Field(default="", max_length=500)


def _ckpt_thread_id(tenant_id: str, thread_id: str) -> str:
    """命名空间化 checkpoint 线程 ID，防止不同租户使用同名 thread_id 时互相读到对方状态。"""
    return f"{tenant_id}::{thread_id}"


def _public_thread_summary(thread: dict[str, Any] | None) -> dict[str, Any] | None:
    if not thread:
        return thread
    return thread


def create_app(settings: Settings | None = None) -> FastAPI:
    app_settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        svc = build_services(app_settings)
        stack = AsyncExitStack()
        saver = await stack.enter_async_context(AsyncSqliteSaver.from_conn_string(str(app_settings.checkpoint_db_path)))
        graph = build_graph(svc, saver)
        app.state.services = svc
        app.state.graph = graph
        app.state.settings = app_settings
        if app_settings.jwt_secret.startswith("huishuitong-demo-dev-secret"):
            logger.warning("TAXAGENT_JWT_SECRET 仍为演示默认值，公开部署前请通过环境变量设置强随机密钥")
        logger.info("慧税通 demo 已启动：28 节点 LangGraph + SQLite checkpoint（可切换 PostgresSaver）")
        try:
            yield
        finally:
            await stack.aclose()

    app = FastAPI(title="慧税通 · 多 Agent 税务申报 Demo", version="1.0.0", lifespan=lifespan)
    app.state.settings = app_settings

    def get_services(request: Request) -> Services:
        return request.app.state.services

    def get_graph(request: Request):
        return request.app.state.graph

    def get_current_user(
        request: Request,
        creds: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
        svc: Services = Depends(get_services),
    ) -> dict[str, Any]:
        if creds is None or creds.scheme.lower() != "bearer" or not creds.credentials:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="未登录或缺少 Bearer Token",
                                headers={"WWW-Authenticate": "Bearer"})
        try:
            payload = decode_access_token(creds.credentials, secret=svc.settings.jwt_secret, algorithm=svc.settings.jwt_algorithm)
        except pyjwt.PyJWTError:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token 无效或已过期",
                                headers={"WWW-Authenticate": "Bearer"})
        user = svc.db.get_user(payload.get("sub", ""))
        if not user or user["tenant_id"] != payload.get("tenant_id"):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="用户不存在或租户不匹配")
        role = normalize_role(user["role"])
        return {
            "username": user["username"],
            "tenant_id": user["tenant_id"],
            "tenant_name": user["tenant_name"],
            "display_name": user["display_name"],
            "role": role,
            "role_label": role_label(role),
            "permissions": permissions_for(role),
        }

    def require_permission(permission: str):
        """RBAC 依赖：当前登录角色缺少指定权限时返回 403。"""

        def _dep(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
            if not has_permission(user.get("role"), permission):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=(
                        f"无权限执行该操作：需要「{PERMISSION_LABELS.get(permission, permission)}」权限，"
                        f"当前角色为「{user.get('role_label', role_label(user.get('role')))}」"
                    ),
                )
            return user

        return _dep

    # ------------------------------------------------------------------ basic pages
    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(str(app_settings.static_dir / "index.html"))

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon():
        return FileResponse(str(app_settings.static_dir / "favicon.svg"), media_type="image/svg+xml")

    if app_settings.static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(app_settings.static_dir)), name="static")

    # ------------------------------------------------------------------ meta & auth
    @app.get("/api/health")
    async def health(svc: Services = Depends(get_services)):
        return {
            "status": "ok",
            "total_nodes": pipeline_meta()["total_nodes"],
            "checkpoint_backend": svc.settings.checkpoint_backend,
            "time": now_iso(),
        }

    @app.get("/api/meta")
    async def meta(svc: Services = Depends(get_services)):
        return {
            "pipeline": pipeline_meta(),
            "graph": graph_structure(),
            "intent_model": svc.intent.info(),
            "skills": svc.skills.catalog(),
            "skill_catalog_tokens": svc.skills.catalog_tokens(),
            "roles": role_catalog(),
            "demo_period": svc.fixtures.get("demo_period", "2026Q3"),
            "disclaimer": "演示环境：企业、金额、行业基准均为合成数据；算税为简化口径；不会向真实税务机关提交任何数据。",
        }

    @app.post("/api/auth/login")
    async def login(req: LoginRequest, svc: Services = Depends(get_services)):
        user = svc.db.get_user(req.username.strip())
        if not user or not verify_password(req.password, user["password_hash"]):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="用户名或密码错误")
        role = normalize_role(user["role"])
        token = create_access_token(
            subject=user["username"],
            tenant_id=user["tenant_id"],
            display_name=user["display_name"],
            role=role,
            secret=svc.settings.jwt_secret,
            algorithm=svc.settings.jwt_algorithm,
            expires_minutes=svc.settings.access_token_minutes,
        )
        return {
            "access_token": token,
            "token_type": "bearer",
            "user": {
                "username": user["username"],
                "tenant_id": user["tenant_id"],
                "tenant_name": user["tenant_name"],
                "display_name": user["display_name"],
                "role": role,
                "role_label": role_label(role),
                "permissions": permissions_for(role),
            },
        }

    @app.get("/api/me")
    async def me(user: dict[str, Any] = Depends(get_current_user), svc: Services = Depends(get_services)):
        return {"user": user, "enterprises": svc.db.list_enterprises(user["tenant_id"])}

    @app.get("/api/enterprises")
    async def enterprises(user: dict[str, Any] = Depends(get_current_user), svc: Services = Depends(get_services)):
        return {"enterprises": svc.db.list_enterprises(user["tenant_id"])}

    # ------------------------------------------------------------------ chat / HITL
    @app.post("/api/chat")
    async def chat(
        req: ChatRequest,
        request: Request,
        user: dict[str, Any] = Depends(get_current_user),
        svc: Services = Depends(get_services),
        graph=Depends(get_graph),
    ):
        tenant_id = user["tenant_id"]
        message = req.message.strip()
        if not message:
            raise HTTPException(status_code=422, detail="消息不能为空")
        thread_id = (req.thread_id or f"th_{uuid.uuid4().hex[:16]}").strip()
        if not THREAD_ID_RE.match(thread_id):
            raise HTTPException(status_code=422, detail="thread_id 格式非法（仅允许字母、数字、下划线和短横线，长度 8-64）")
        if svc.db.thread_exists(tenant_id, thread_id):
            raise HTTPException(status_code=409, detail="thread_id 已存在，请使用新的 thread_id")
        svc.db.create_thread(
            thread_id=thread_id,
            tenant_id=tenant_id,
            user_id=user["username"],
            enterprise_id=None,
            title=message[:40],
            message=message,
        )
        cfg = {"configurable": {"thread_id": _ckpt_thread_id(tenant_id, thread_id)}}
        input_state: dict[str, Any] = {
            "tenant_id": tenant_id,
            "user_id": user["username"],
            "thread_id": thread_id,
            "message": message,
        }
        if req.period:
            input_state["requested_period"] = req.period.strip()
        try:
            result = await graph.ainvoke(input_state, cfg)
        except Exception as exc:  # noqa: BLE001
            logger.exception("chat execution failed thread=%s", thread_id)
            err = {"type": "error", "status": "failed", "title": "执行失败", "summary": f"任务执行失败：{type(exc).__name__}",
                   "answer_text": f"任务执行失败：{type(exc).__name__}。请检查服务端日志或重新发起任务。"}
            svc.db.update_thread(tenant_id, thread_id, status="failed", result_json=err)
            await svc.events.publish(tenant_id, {"type": "thread_failed", "thread_id": thread_id, "message": err["summary"]})
            raise HTTPException(status_code=500, detail=err["summary"])

        if isinstance(result, dict) and result.get("__interrupt__"):
            payload = result["__interrupt__"][0].value
            ent = result.get("enterprise") or {}
            svc.db.update_thread(
                tenant_id,
                thread_id,
                status="waiting_approval",
                enterprise_id=result.get("enterprise_id"),
                approval_payload_json=payload,
                approval_json=None,
            )
            notif_id = svc.db.add_notification(
                tenant_id,
                thread_id,
                "approval_required",
                f"待审批：{ent.get('name', '企业')} {ent.get('tax_period', '')} 申报",
                {"thread_id": thread_id, "risk_level": payload.get("risk_level"), "tax_summary": payload.get("tax_summary")},
            )
            await svc.events.publish(
                tenant_id,
                {
                    "type": "approval_required",
                    "thread_id": thread_id,
                    "node": "approval_gate",
                    "subgraph": "audit",
                    "label": "人工审批挂起",
                    "message": f"待办通知：{ent.get('name', '企业')} 申报需要人工复核（风险等级 {payload.get('risk_level')}）",
                    "data": {
                        "thread_id": thread_id,
                        "risk_level": payload.get("risk_level"),
                        "tax_summary": payload.get("tax_summary"),
                        "notification_id": notif_id,
                    },
                    "ts": now_iso(),
                },
            )
            return {
                "thread_id": thread_id,
                "status": "waiting_approval",
                "interrupt": payload,
                "thread": _public_thread_summary(svc.db.get_thread(tenant_id, thread_id)),
            }

        response = (result or {}).get("response") or {"type": "error", "status": "failed", "summary": "未生成响应"}
        final_status = (result or {}).get("status") or response.get("status") or "completed"
        svc.db.update_thread(
            tenant_id,
            thread_id,
            status=final_status,
            enterprise_id=(result or {}).get("enterprise_id"),
            result_json=response,
            approval_payload_json=(result or {}).get("approval_payload") or None,
            approval_json=(result or {}).get("approval") or None,
        )
        event_type = "thread_rejected" if final_status == "rejected" else "thread_completed"
        await svc.events.publish(
            tenant_id,
            {
                "type": event_type,
                "thread_id": thread_id,
                "message": response.get("summary") or "任务完成",
                "data": {"status": final_status, "type": response.get("type")},
                "ts": now_iso(),
            },
        )
        return {
            "thread_id": thread_id,
            "status": final_status,
            "response": response,
            "thread": _public_thread_summary(svc.db.get_thread(tenant_id, thread_id)),
        }

    @app.post("/api/threads/{thread_id}/approve")
    async def approve_thread(
        thread_id: str,
        req: ApprovalRequest,
        user: dict[str, Any] = Depends(require_permission("approval:decide")),
        svc: Services = Depends(get_services),
        graph=Depends(get_graph),
    ):
        tenant_id = user["tenant_id"]
        thread = svc.db.get_thread(tenant_id, thread_id)
        if not thread:
            raise HTTPException(status_code=404, detail="线程不存在")
        if thread["status"] != "waiting_approval":
            raise HTTPException(status_code=409, detail=f"当前线程状态为 {thread['status']}，不在待审批状态")
        cfg = {"configurable": {"thread_id": _ckpt_thread_id(tenant_id, thread_id)}}
        resume_value = {
            "decision": req.decision,
            "comment": req.comment.strip(),
            "approver": user["display_name"],
            "approver_username": user["username"],
            "approver_role": user["role"],
            "decided_at": now_iso(),
        }
        await svc.events.publish(
            tenant_id,
            {
                "type": "approval_resolved",
                "thread_id": thread_id,
                "node": "approval_gate",
                "subgraph": "audit",
                "label": "人工审批",
                "message": f"人工审批：{'同意申报' if req.decision == 'approve' else '驳回'}"
                + (f"（意见：{req.comment.strip()}）" if req.comment.strip() else "")
                + f"｜审批人 {user['display_name']}（{user['role_label']}）",
                "data": {"decision": req.decision, "comment": req.comment.strip(), "approver": user["display_name"]},
                "ts": now_iso(),
            },
        )
        try:
            result = await graph.ainvoke(Command(resume=resume_value), cfg)
        except Exception as exc:  # noqa: BLE001
            logger.exception("approval resume failed thread=%s", thread_id)
            err = {"type": "error", "status": "failed", "title": "恢复执行失败", "summary": f"恢复执行失败：{type(exc).__name__}",
                   "answer_text": f"恢复执行失败：{type(exc).__name__}。"}
            svc.db.update_thread(tenant_id, thread_id, status="failed", result_json=err)
            await svc.events.publish(tenant_id, {"type": "thread_failed", "thread_id": thread_id, "message": err["summary"]})
            raise HTTPException(status_code=500, detail=err["summary"])

        if isinstance(result, dict) and result.get("__interrupt__"):
            # 理论上不会再次中断；若发生则保持待审批并返回新的 interrupt
            payload = result["__interrupt__"][0].value
            svc.db.update_thread(tenant_id, thread_id, status="waiting_approval", approval_payload_json=payload)
            return {"thread_id": thread_id, "status": "waiting_approval", "interrupt": payload,
                    "thread": svc.db.get_thread(tenant_id, thread_id)}

        response = (result or {}).get("response") or {"type": "error", "status": "failed", "summary": "未生成响应"}
        final_status = (result or {}).get("status") or response.get("status") or "completed"
        svc.db.update_thread(
            tenant_id,
            thread_id,
            status=final_status,
            result_json=response,
            approval_payload_json=(result or {}).get("approval_payload") or thread.get("approval_payload_json"),
            approval_json=(result or {}).get("approval") or None,
        )
        event_type = "thread_completed" if final_status == "completed" else "thread_rejected"
        await svc.events.publish(
            tenant_id,
            {
                "type": event_type,
                "thread_id": thread_id,
                "message": response.get("summary") or "任务完成",
                "data": {"status": final_status, "type": response.get("type")},
                "ts": now_iso(),
            },
        )
        return {
            "thread_id": thread_id,
            "status": final_status,
            "response": response,
            "thread": svc.db.get_thread(tenant_id, thread_id),
        }

    # ------------------------------------------------------------------ threads / notifications
    @app.get("/api/threads")
    async def list_threads(limit: int = Query(default=20, ge=1, le=100), user: dict[str, Any] = Depends(get_current_user),
                           svc: Services = Depends(get_services)):
        return {"threads": svc.db.list_threads(user["tenant_id"], limit=limit)}

    @app.get("/api/threads/{thread_id}")
    async def get_thread(thread_id: str, user: dict[str, Any] = Depends(get_current_user), svc: Services = Depends(get_services)):
        thread = svc.db.get_thread(user["tenant_id"], thread_id)
        if not thread:
            raise HTTPException(status_code=404, detail="线程不存在")
        events = svc.db.list_events(user["tenant_id"], thread_id)
        return {"thread": thread, "events": events}

    @app.get("/api/threads/{thread_id}/events")
    async def thread_events(thread_id: str, user: dict[str, Any] = Depends(get_current_user), svc: Services = Depends(get_services)):
        if not svc.db.thread_exists(user["tenant_id"], thread_id):
            raise HTTPException(status_code=404, detail="线程不存在")
        return {"events": svc.db.list_events(user["tenant_id"], thread_id)}

    @app.get("/api/notifications")
    async def notifications(user: dict[str, Any] = Depends(get_current_user), svc: Services = Depends(get_services)):
        return {"notifications": svc.db.list_notifications(user["tenant_id"])}

    @app.get("/api/skills")
    async def skills(svc: Services = Depends(get_services)):
        return {"catalog": svc.skills.catalog(), "catalog_tokens": svc.skills.catalog_tokens()}

    # ------------------------------------------------------------------ invoices (upload → calc)
    PERIOD_RE = re.compile(r"^[A-Za-z0-9_-]{4,16}$")
    MAX_UPLOAD_BYTES = 2 * 1024 * 1024

    def _resolve_invoice_scope(svc: Services, user: dict[str, Any], enterprise_id: str, period: str | None) -> tuple[dict[str, Any], str]:
        ent = svc.db.get_enterprise(user["tenant_id"], enterprise_id.strip())
        if not ent:
            raise HTTPException(status_code=404, detail="企业不存在或不属于当前租户")
        resolved = (period or ent["tax_period"] or "").strip()
        if not PERIOD_RE.match(resolved):
            raise HTTPException(status_code=422, detail="period 格式非法（仅允许字母、数字、下划线和短横线，长度 4-16，例如 2026Q3）")
        return ent, resolved

    def _invoice_payload(svc: Services, user: dict[str, Any], ent: dict[str, Any], period: str) -> dict[str, Any]:
        rows = svc.db.list_uploaded_invoices(user["tenant_id"], ent["id"], period)
        summary = summarize_uploaded(rows)
        return {
            "enterprise_id": ent["id"],
            "enterprise_name": ent["name"],
            "period": period,
            "uploads": svc.db.list_invoice_uploads(user["tenant_id"], ent["id"], period),
            "summary": summary,
            "invoices": rows,
            "note": (
                "上传发票按 (租户, 企业, 期间, 发票号码, 方向) 去重。下一次算税/生成申报表时："
                "销项、进项都上传则完全按上传发票计算；只上传一个方向则覆盖上游同方向发票，另一方向仍取上游。"
            ),
            "disclaimer": "演示环境：上传发票仅保存在本地 SQLite，用于演示“上传发票 → 按发票内容算税申报”流程。",
        }

    @app.post("/api/invoices/upload", status_code=status.HTTP_201_CREATED)
    async def upload_invoices(
        file: UploadFile = File(...),
        enterprise_id: str = Form(...),
        period: str | None = Form(default=None),
        user: dict[str, Any] = Depends(require_permission("invoice:manage")),
        svc: Services = Depends(get_services),
    ):
        ent, resolved_period = _resolve_invoice_scope(svc, user, enterprise_id, period)
        raw = await file.read()
        if len(raw) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail=f"文件过大：上限 {MAX_UPLOAD_BYTES // 1024 // 1024} MB")
        filename = (file.filename or "upload").strip()
        try:
            items = parse_invoice_file(filename, raw)
            invoices = normalize_invoices(items, ent)
        except UnsupportedInvoiceFormat as exc:
            raise HTTPException(status_code=415, detail=str(exc))
        except InvoiceParseError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        except InvoiceValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

        batch_id = "inv_" + uuid.uuid4().hex[:12]
        saved = svc.db.save_uploaded_invoices(
            tenant_id=user["tenant_id"],
            enterprise_id=ent["id"],
            period=resolved_period,
            batch_id=batch_id,
            filename=filename,
            uploaded_by=user["username"],
            invoices=invoices,
        )
        payload = _invoice_payload(svc, user, ent, resolved_period)
        return {
            "batch_id": batch_id,
            "enterprise_id": ent["id"],
            "enterprise_name": ent["name"],
            "period": resolved_period,
            "filename": filename,
            "uploaded_by": user["username"],
            "uploaded_at": saved["uploaded_at"],
            "this_upload": {
                "received": saved["received_count"],
                "inserted": saved["inserted_count"],
                "duplicates": saved["duplicate_count"],
                "output_count": sum(1 for x in invoices if x["direction"] == "output"),
                "input_count": sum(1 for x in invoices if x["direction"] == "input"),
                "entertainment_input_tax": summarize_uploaded(invoices)["entertainment_input_tax"],
            },
            "summary": payload["summary"],
            "preview": payload["invoices"][:5],
            "note": payload["note"],
        }

    def _form_bool(value: str | None, label: str, default: bool = False) -> bool:
        if value is None or not str(value).strip():
            return default
        text = str(value).strip().lower()
        if text in ("1", "true", "yes", "y", "是", "减半"):
            return True
        if text in ("0", "false", "no", "n", "否", "标准"):
            return False
        raise HTTPException(status_code=422, detail=f"{label} 取值无法识别：{value!r}（请填 是/否 或 true/false）")

    @app.post("/api/invoices/calculate")
    async def calculate_invoice_taxes_standalone(
        file: UploadFile = File(...),
        period: str | None = Form(default=None),
        self_tax_id: str | None = Form(default=None),
        self_name: str | None = Form(default=None),
        default_direction: str | None = Form(default=None),
        small_low_profit: str | None = Form(default=None),
        user: dict[str, Any] = Depends(require_permission("invoice:manage")),
    ):
        """不绑定预设企业：上传任意 JSON / CSV 发票，直接测算发票税额。

        不读取、不写入任何企业上传发票数据；仅根据本次文件计算。
        """
        raw = await file.read()
        if len(raw) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail=f"文件过大：上限 {MAX_UPLOAD_BYTES // 1024 // 1024} MB")
        filename = (file.filename or "upload").strip()
        period_clean = (period or "").strip() or None
        if period_clean and not PERIOD_RE.match(period_clean):
            raise HTTPException(status_code=422, detail="period 格式非法（仅允许字母、数字、下划线和短横线，长度 4-16，例如 2026Q3）")

        direction_in = (default_direction or "").strip()
        if direction_in.lower() in ("", "auto", "自动", "自动识别"):
            direction_in = ""
        small = _form_bool(small_low_profit, "small_low_profit", default=False)
        try:
            items = parse_invoice_file(filename, raw)
            invoices, identity = normalize_invoices_with_meta(
                items,
                None,
                self_tax_id=(self_tax_id or "").strip() or None,
                self_name=(self_name or "").strip() or None,
                default_direction=direction_in or None,
            )
        except UnsupportedInvoiceFormat as exc:
            raise HTTPException(status_code=415, detail=str(exc))
        except InvoiceParseError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        except InvoiceValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

        calc = calculate_standalone_invoices(invoices, small_low_profit=small)
        preview = [{k: v for k, v in inv.items() if k != "raw"} for inv in invoices]
        return {
            "mode": "standalone",
            "filename": filename,
            "period": period_clean,
            "calculated_by": user["username"],
            "calculated_at": now_iso(),
            "identity": identity,
            "invoices": preview,
            **calc,
            "note": (
                "独立测算不绑定任何预设企业，也不写入企业上传发票表或申报数据；"
                "仅根据本次文件中的发票计算。"
            ),
            "disclaimer": "演示环境：仅按上传发票做税额测算，不构成税务意见；企业所得税无法仅凭发票完整计算。",
        }

    @app.get("/api/invoices")
    async def list_invoices(
        enterprise_id: str = Query(...),
        period: str | None = Query(default=None),
        user: dict[str, Any] = Depends(require_permission("invoice:manage")),
        svc: Services = Depends(get_services),
    ):
        ent, resolved_period = _resolve_invoice_scope(svc, user, enterprise_id, period)
        return _invoice_payload(svc, user, ent, resolved_period)

    @app.delete("/api/invoices")
    async def clear_invoices(
        enterprise_id: str = Query(...),
        period: str | None = Query(default=None),
        user: dict[str, Any] = Depends(require_permission("invoice:manage")),
        svc: Services = Depends(get_services),
    ):
        ent, resolved_period = _resolve_invoice_scope(svc, user, enterprise_id, period)
        deleted = svc.db.delete_uploaded_invoices(user["tenant_id"], ent["id"], resolved_period)
        return {
            "enterprise_id": ent["id"],
            "period": resolved_period,
            "deleted_invoices": deleted["deleted_invoices"],
            "message": "已清除上传发票，后续算税将恢复使用上游发票系统数据（含四级降级）。",
        }

    # ------------------------------------------------------------------ SSE
    @app.get("/api/events")
    async def sse_events(
        request: Request,
        token: str | None = Query(default=None),
        svc: Services = Depends(get_services),
    ):
        raw = token
        if not raw:
            auth = request.headers.get("authorization", "")
            if auth.lower().startswith("bearer "):
                raw = auth[7:].strip()
        if not raw:
            raise HTTPException(status_code=401, detail="缺少访问令牌")
        try:
            payload = decode_access_token(raw, secret=svc.settings.jwt_secret, algorithm=svc.settings.jwt_algorithm)
        except pyjwt.PyJWTError:
            raise HTTPException(status_code=401, detail="Token 无效或已过期")
        user = svc.db.get_user(payload.get("sub", ""))
        if not user or user["tenant_id"] != payload.get("tenant_id"):
            raise HTTPException(status_code=401, detail="用户不存在或租户不匹配")
        tenant_id = user["tenant_id"]
        queue = svc.events.subscribe(tenant_id)

        async def event_generator():
            try:
                yield "retry: 3000\n\n"
                yield f"event: hello\ndata: {json.dumps({'tenant_id': tenant_id, 'ts': now_iso()}, ensure_ascii=False)}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        ev = await asyncio.wait_for(queue.get(), timeout=15.0)
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
                        continue
                    yield f"id: {ev.get('id', 0)}\nevent: {ev.get('type', 'info')}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
            finally:
                svc.events.unsubscribe(tenant_id, queue)

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
        )

    return app


app = create_app()
