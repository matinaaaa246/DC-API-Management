import asyncio
import json
import logging
import time
from typing import Any, Dict, List, Optional, Union

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from app.config import settings
from app.providers.base import CookieExpiredError, ProviderError, ResourceExhaustedError
from app.rate_limiter import QuotaBlockedError

logger = logging.getLogger(__name__)


# ------------------------------------------------------------------
# Request Schemas
# ------------------------------------------------------------------
class AskPayload(BaseModel):
    prompt: Optional[str] = None
    prompt1: Optional[str] = None
    prompt2: Optional[str] = ""
    provider: Optional[str] = None


class ChatMessage(BaseModel):
    role: str
    content: Union[str, List[Dict[str, Any]]]


class ChatCompletionPayload(BaseModel):
    model: Optional[str] = None
    messages: List[ChatMessage] = Field(default_factory=list)
    stream: Optional[bool] = False
    provider: Optional[str] = None


# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------
def extract_api_key(request: Request) -> Optional[str]:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
        if token:
            return token
    x_key = request.headers.get("x-api-key", "").strip()
    if x_key:
        return x_key
    q_key = request.query_params.get("api_key", "").strip()
    if q_key:
        return q_key
    return None


def _extract_message_text(content: Union[str, List[Dict[str, Any]]]) -> str:
    if isinstance(content, str):
        return content.strip()
    parts: List[str] = []
    for item in content:
        if isinstance(item, dict) and item.get("type") == "text":
            t = str(item.get("text", "")).strip()
            if t:
                parts.append(t)
    return "\n".join(parts).strip()


def build_prompt_from_messages(messages: List[ChatMessage]) -> str:
    if not messages:
        return ""
    if len(messages) == 1:
        return _extract_message_text(messages[0].content)

    # Preserve conversation context when multiple messages (e.g., system + user history) are supplied
    lines: List[str] = []
    for msg in messages:
        txt = _extract_message_text(msg.content)
        if not txt:
            continue
        role = msg.role.strip().lower()
        if role == "system":
            lines.append(f"[System Instructions]\n{txt}")
        elif role == "assistant":
            lines.append(f"[Assistant]\n{txt}")
        else:
            lines.append(f"[User]\n{txt}")
    return "\n\n".join(lines).strip()


def _verify_auth(api: Dict[str, Any], request: Request) -> None:
    if not api.get("require_auth", True):
        return
    supplied = extract_api_key(request)
    if not supplied or supplied != api["api_key"]:
        raise HTTPException(
            status_code=401,
            detail="کلید API نامعتبر یا ارسال نشده است. از هدر Authorization: Bearer <API_KEY> یا X-API-Key استفاده کنید.",
        )


def _infer_provider_from_model(model: Optional[str]) -> Optional[str]:
    if not model:
        return None
    low = model.lower()
    if "deepseek" in low:
        return "deepseek"
    if "claude" in low:
        return "claude"
    if "gemini" in low:
        return "gemini"
    return None


async def _execute_api_prompt(
    runtime: Any,
    api: Dict[str, Any],
    request: Request,
    prompt1: str,
    prompt2: str = "",
    requested_provider: Optional[str] = None,
    forced_provider: Optional[str] = None,
) -> Dict[str, Any]:
    _verify_auth(api, request)

    if not prompt1 or not prompt1.strip():
        raise HTTPException(status_code=400, detail="متن پرامپت نمی‌تواند خالی باشد.")

    effective_req_provider = forced_provider or requested_provider
    try:
        provider_obj = runtime.providers.resolve_for_api(api["provider"], effective_req_provider)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    combined_prompt = prompt1 if not prompt2 else f"{prompt1}\n\n{prompt2}"
    try:
        async with runtime.quota_guard.reserve(
            api_id=api["id"],
            prompt_text=combined_prompt,
            provider_for_log=provider_obj.provider_name,
        ) as reservation:
            active_api = reservation.api
            start = time.perf_counter()
            try:
                result = await provider_obj.process_prompt(
                    prompt=prompt1.strip(),
                    prompt2=(prompt2 or "").strip(),
                    allowed_cookies=active_api.get("allowed_cookies"),
                )
            except ResourceExhaustedError as e:
                latency = int((time.perf_counter() - start) * 1000)
                await reservation.commit_log(
                    provider=provider_obj.provider_name,
                    status_code=429,
                    outcome="failed",
                    prompt_preview=prompt1,
                    error_message=str(e),
                    latency_ms=latency,
                )
                raise HTTPException(status_code=429, detail=str(e)) from e
            except (CookieExpiredError, ProviderError) as e:
                latency = int((time.perf_counter() - start) * 1000)
                await reservation.commit_log(
                    provider=provider_obj.provider_name,
                    status_code=503,
                    outcome="failed",
                    prompt_preview=prompt1,
                    error_message=str(e),
                    latency_ms=latency,
                )
                raise HTTPException(status_code=503, detail=str(e)) from e
            except Exception as e:
                latency = int((time.perf_counter() - start) * 1000)
                logger.exception("Unexpected error handling API '%s': %s", active_api["slug"], e)
                await reservation.commit_log(
                    provider=provider_obj.provider_name,
                    status_code=500,
                    outcome="failed",
                    prompt_preview=prompt1,
                    error_message=str(e),
                    latency_ms=latency,
                )
                raise HTTPException(status_code=500, detail=f"خطای داخلی پردازش: {e}") from e

            await reservation.commit_log(
                provider=result.provider,
                cookie_filename=result.cookie_filename,
                status_code=200,
                outcome="success",
                prompt_preview=prompt1,
                latency_ms=result.latency_ms,
            )
            return {
                "status": "success",
                "api_id": active_api["id"],
                "api_slug": active_api["slug"],
                "provider": result.provider,
                "cookie_used": result.cookie_filename,
                "latency_ms": result.latency_ms,
                "response": result.text,
            }

    except QuotaBlockedError as qerr:
        headers = {}
        if qerr.retry_after is not None:
            headers["Retry-After"] = str(qerr.retry_after)
        return JSONResponse(
            status_code=qerr.status_code,
            content={
                "status": "blocked",
                "error": qerr.error_code,
                "detail": qerr.detail,
                "retry_after": qerr.retry_after,
            },
            headers=headers,
        )


def _format_openai_completion(result_dict: Dict[str, Any], prompt_text: str, model_name: Optional[str]) -> Dict[str, Any]:
    reply = result_dict["response"]
    now_ts = int(time.time())
    default_models = {
        "claude": "claude-3-5-sonnet",
        "deepseek": "deepseek-chat",
        "gemini": "gemini-2.5-flash",
    }
    default_model = default_models.get(result_dict["provider"], "claude-3-5-sonnet")
    return {
        "id": f"chatcmpl-{now_ts}-{result_dict['api_id']}",
        "object": "chat.completion",
        "created": now_ts,
        "model": model_name or default_model,
        "provider": result_dict["provider"],
        "cookie_used": result_dict["cookie_used"],
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": reply,
                },
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": len(prompt_text.split()),
            "completion_tokens": len(reply.split()),
            "total_tokens": len(prompt_text.split()) + len(reply.split()),
        },
    }


def _format_openai_sse_stream(result_dict: Dict[str, Any], model_name: Optional[str]) -> StreamingResponse:
    reply = result_dict["response"]
    now_ts = int(time.time())
    default_models = {
        "claude": "claude-3-5-sonnet",
        "deepseek": "deepseek-chat",
        "gemini": "gemini-2.5-flash",
    }
    model = model_name or default_models.get(result_dict["provider"], "claude-3-5-sonnet")
    chunk_id = f"chatcmpl-{now_ts}-{result_dict['api_id']}"

    async def _gen():
        first_chunk = {
            "id": chunk_id,
            "object": "chat.completion.chunk",
            "created": now_ts,
            "model": model,
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": reply}, "finish_reason": None}],
        }
        yield f"data: {json.dumps(first_chunk, ensure_ascii=False)}\n\n"
        end_chunk = {
            "id": chunk_id,
            "object": "chat.completion.chunk",
            "created": now_ts,
            "model": model,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        }
        yield f"data: {json.dumps(end_chunk, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(_gen(), media_type="text/event-stream")


def _models_list_for_provider(provider: str) -> Dict[str, Any]:
    now_ts = int(time.time())
    catalog = {
        "claude": ["claude-3-5-sonnet", "claude-3-7-sonnet"],
        "deepseek": ["deepseek-chat", "deepseek-reasoner"],
        "gemini": ["gemini-2.5-flash", "gemini-2.5-pro"],
    }
    if provider in catalog:
        ids = catalog[provider]
    else:
        ids = catalog["claude"] + catalog["deepseek"] + catalog["gemini"]
    return {
        "object": "list",
        "data": [{"id": mid, "object": "model", "created": now_ts, "owned_by": "dc-api-management"} for mid in ids],
    }


def _attach_cors(app: FastAPI) -> None:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )


# ------------------------------------------------------------------
# Main Unified FastAPI Gateway
# ------------------------------------------------------------------
def build_main_app(runtime: Any) -> FastAPI:
    app = FastAPI(
        title="DC API Management Gateway",
        description="Unified Claude (COOKIES1), DeepSeek (COOKIES2) & Gemini (COOKIES3) Dynamic FastAPI Gateway",
        version="2.2.0",
    )
    _attach_cors(app)

    @app.get("/")
    @app.head("/")
    @app.get("/health")
    async def root_health():
        stats = await runtime.db.get_global_stats()
        uptime_sec = int(time.time() - runtime.started_at)
        return {
            "status": "ok",
            "service": "DC API Management",
            "uptime_seconds": uptime_sec,
            "ram_mb": runtime.get_ram_mb(),
            "low_ram_mode": settings.LOW_RAM_MODE,
            "browser_proxy_enabled": bool(settings.BROWSER_PROXY_URL),
            "browser_pool": runtime.providers.browser_pool.stats(),
            "cookie_shield": runtime.cookie_shield.stats(),
            "apis": {
                "total": stats["total_apis"],
                "active": stats["active_apis"],
                "frozen": stats["frozen_apis"],
                "disabled": stats["disabled_apis"],
            },
            "cookies": {
                "COOKIES1_claude": stats["cookies"]["claude"],
                "COOKIES2_deepseek": stats["cookies"]["deepseek"],
                "COOKIES3_gemini": stats["cookies"]["gemini"],
            },
            "dedicated_ports_running": sorted(runtime.server_manager.running_ports()),
        }

    async def _require_api_by_slug(slug: str) -> Dict[str, Any]:
        api = await runtime.db.get_api_by_slug(slug)
        if not api:
            raise HTTPException(status_code=404, detail=f"API با مسیر '{slug}' یافت نشد.")
        return api

    @app.get("/api/{slug}/status")
    async def api_status(slug: str, request: Request):
        api = await _require_api_by_slug(slug)
        _verify_auth(api, request)
        snapshot = await runtime.quota_guard.get_quota_snapshot(api)
        return {
            "id": api["id"],
            "name": api["name"],
            "slug": api["slug"],
            "provider": api["provider"],
            "dedicated_port": api.get("dedicated_port"),
            **snapshot,
        }

    @app.post("/api/{slug}/ask")
    async def dynamic_ask(slug: str, payload: AskPayload, request: Request):
        api = await _require_api_by_slug(slug)
        p1 = payload.prompt if payload.prompt is not None else (payload.prompt1 or "")
        return await _execute_api_prompt(
            runtime=runtime,
            api=api,
            request=request,
            prompt1=p1,
            prompt2=payload.prompt2 or "",
            requested_provider=payload.provider,
        )

    @app.post("/api/claude/{slug}")
    async def dynamic_claude_route(slug: str, payload: AskPayload, request: Request):
        api = await _require_api_by_slug(slug)
        p1 = payload.prompt if payload.prompt is not None else (payload.prompt1 or "")
        return await _execute_api_prompt(
            runtime=runtime,
            api=api,
            request=request,
            prompt1=p1,
            prompt2=payload.prompt2 or "",
            forced_provider="claude",
        )

    @app.post("/api/deepseek/{slug}")
    async def dynamic_deepseek_route(slug: str, payload: AskPayload, request: Request):
        api = await _require_api_by_slug(slug)
        p1 = payload.prompt1 if payload.prompt1 is not None else (payload.prompt or "")
        return await _execute_api_prompt(
            runtime=runtime,
            api=api,
            request=request,
            prompt1=p1,
            prompt2=payload.prompt2 or "",
            forced_provider="deepseek",
        )

    @app.post("/api/gemini/{slug}")
    async def dynamic_gemini_route(slug: str, payload: AskPayload, request: Request):
        api = await _require_api_by_slug(slug)
        p1 = payload.prompt if payload.prompt is not None else (payload.prompt1 or "")
        return await _execute_api_prompt(
            runtime=runtime,
            api=api,
            request=request,
            prompt1=p1,
            prompt2=payload.prompt2 or "",
            forced_provider="gemini",
        )

    @app.get("/api/{slug}/v1/models")
    async def dynamic_models(slug: str, request: Request):
        api = await _require_api_by_slug(slug)
        _verify_auth(api, request)
        return _models_list_for_provider(api["provider"])

    @app.post("/api/{slug}/v1/chat/completions")
    async def dynamic_chat_completions(slug: str, payload: ChatCompletionPayload, request: Request):
        api = await _require_api_by_slug(slug)
        prompt_text = build_prompt_from_messages(payload.messages)
        req_prov = payload.provider or _infer_provider_from_model(payload.model)
        res = await _execute_api_prompt(
            runtime=runtime,
            api=api,
            request=request,
            prompt1=prompt_text,
            requested_provider=req_prov,
        )
        if isinstance(res, JSONResponse):
            return res
        if payload.stream:
            return _format_openai_sse_stream(res, payload.model)
        return _format_openai_completion(res, prompt_text, payload.model)

    return app


# ------------------------------------------------------------------
# Optional Dedicated Per-API FastAPI Server (Custom Port Mode)
# ------------------------------------------------------------------
def build_dedicated_api_app(runtime: Any, api_id: int) -> FastAPI:
    app = FastAPI(title=f"DC Dedicated API #{api_id}", version="2.2.0")
    _attach_cors(app)

    async def _require_api() -> Dict[str, Any]:
        api = await runtime.db.get_api_by_id(api_id)
        if not api:
            raise HTTPException(status_code=404, detail="این API حذف شده است.")
        return api

    @app.get("/")
    @app.head("/")
    @app.get("/health")
    async def dedicated_health():
        api = await _require_api()
        return {
            "status": "ok",
            "api_id": api["id"],
            "name": api["name"],
            "slug": api["slug"],
            "provider": api["provider"],
            "api_status": api["status"],
            "dedicated_port": api.get("dedicated_port"),
        }

    @app.get("/status")
    async def dedicated_status(request: Request):
        api = await _require_api()
        _verify_auth(api, request)
        snapshot = await runtime.quota_guard.get_quota_snapshot(api)
        return {
            "id": api["id"],
            "name": api["name"],
            "slug": api["slug"],
            "provider": api["provider"],
            "dedicated_port": api.get("dedicated_port"),
            **snapshot,
        }

    @app.get("/v1/models")
    async def dedicated_models(request: Request):
        api = await _require_api()
        _verify_auth(api, request)
        return _models_list_for_provider(api["provider"])

    @app.post("/ask")
    async def dedicated_ask(payload: AskPayload, request: Request):
        api = await _require_api()
        p1 = payload.prompt if payload.prompt is not None else (payload.prompt1 or "")
        return await _execute_api_prompt(
            runtime=runtime,
            api=api,
            request=request,
            prompt1=p1,
            prompt2=payload.prompt2 or "",
            requested_provider=payload.provider,
        )

    @app.post("/v1/chat/completions")
    async def dedicated_chat(payload: ChatCompletionPayload, request: Request):
        api = await _require_api()
        prompt_text = build_prompt_from_messages(payload.messages)
        req_prov = payload.provider or _infer_provider_from_model(payload.model)
        res = await _execute_api_prompt(
            runtime=runtime,
            api=api,
            request=request,
            prompt1=prompt_text,
            requested_provider=req_prov,
        )
        if isinstance(res, JSONResponse):
            return res
        if payload.stream:
            return _format_openai_sse_stream(res, payload.model)
        return _format_openai_completion(res, prompt_text, payload.model)

    return app


class DynamicServerManager:
    """
    Dynamically launches and shuts down optional dedicated FastAPI uvicorn servers
    whenever an API is assigned a dedicated port via the Telegram bot.
    """

    def __init__(self, runtime: Any):
        self.runtime = runtime
        self._servers: Dict[int, uvicorn.Server] = {}
        self._tasks: Dict[int, asyncio.Task[Any]] = {}
        self._lock = asyncio.Lock()

    def running_ports(self) -> List[int]:
        return [port for port, task in self._tasks.items() if not task.done()]

    async def start_port(self, api_id: int, port: int) -> None:
        async with self._lock:
            if port == settings.API_PORT:
                raise ValueError(f"پورت {port} توسط سرور اصلی اشغال است.")
            if port in self._tasks and not self._tasks[port].done():
                return

            sub_app = build_dedicated_api_app(self.runtime, api_id)
            config = uvicorn.Config(
                sub_app,
                host=settings.API_HOST,
                port=port,
                log_level="warning",
                access_log=False,
            )
            server = uvicorn.Server(config)
            # Disable signal handlers on child servers so main loop controls shutdown
            server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
            task = asyncio.create_task(server.serve(), name=f"dedicated-api-{api_id}-port-{port}")

            self._servers[port] = server
            self._tasks[port] = task

            # Give uvicorn a moment to bind and detect immediate bind errors
            await asyncio.sleep(0.35)
            if task.done():
                exc = task.exception()
                self._servers.pop(port, None)
                self._tasks.pop(port, None)
                raise RuntimeError(f"خطا در راه‌اندازی سرور روی پورت {port}: {exc}")

            logger.info("Started dedicated FastAPI instance for API #%d on port %d", api_id, port)

    async def stop_port(self, port: int) -> None:
        async with self._lock:
            server = self._servers.pop(port, None)
            task = self._tasks.pop(port, None)
            if server is not None:
                server.should_exit = True
            if task is not None and not task.done():
                try:
                    await asyncio.wait_for(task, timeout=5.0)
                except asyncio.TimeoutError:
                    task.cancel()
                except Exception:
                    pass
            logger.info("Stopped dedicated FastAPI instance on port %d", port)

    async def sync_port(self, api_id: int, old_port: Optional[int], new_port: Optional[int]) -> None:
        if old_port and old_port != new_port:
            await self.stop_port(old_port)
        if new_port and new_port != old_port:
            await self.start_port(api_id, new_port)

    async def start_all_from_db(self) -> None:
        apis = await self.runtime.db.list_apis()
        for api in apis:
            port = api.get("dedicated_port")
            if port:
                try:
                    await self.start_port(api["id"], port)
                except Exception as e:
                    logger.error("Failed to start dedicated port %s for API #%s: %s", port, api["id"], e)

    async def stop_all(self) -> None:
        ports = list(self._servers.keys())
        for port in ports:
            await self.stop_port(port)
