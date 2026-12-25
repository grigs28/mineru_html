"""MinerU 多卡控制器 HTTP 入口：对外保持原 MinerU API，内部按卡转发。"""
from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
import re
import secrets
import tempfile
import time
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, quote, unquote, urlencode

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.background import BackgroundTask

from . import __version__
from .config import Settings
from .placement import PlacementRejected
from .service import CardState, MultiCardService, ServiceError

log = logging.getLogger("mineru.multicard")

WORK_PATHS = {
    "/api/upload_with_progress",
    "/api/queue/start",
    "/file_parse",
}
BROADCAST_PATHS = {
    "/api/file_list",
    "/api/remove_file",
    "/api/clear_all",
    "/api/delete_output_files",
    "/api/queue/stop",
    "/api/start_background_processing",
}
HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length",
    "accept-encoding", "x-control-token",
    # 用户/Aster 凭据绝不转发给卡内引擎（防泄漏）
    "authorization", "x-api-key", "x-aster-api-key", "apikey", "cookie",
}
TASK_PATH_RE = re.compile(r"^/api/task/([^/]+)(?:/|$)")
TASK_DETAIL_PATH_RE = re.compile(r"^/api/task/([^/]+)$")
TASK_ID_PATH_RE = re.compile(r"^/download_progress/([^/]+)(?:/|$)")


def extract_task_id(path: str, query: str) -> str | None:
    if path == "/api/tasks":
        return None
    m = TASK_PATH_RE.match(path) or TASK_ID_PATH_RE.match(path)
    if m:
        return unquote(m.group(1))
    qs = parse_qs(query)
    for key in ("task_id", "object_id"):
        values = qs.get(key) or []
        if values and values[0]:
            return values[0]
    return None


def task_id_from_output_path(path: str, task_map: dict[str, int]) -> str | None:
    if not path.startswith("/output/raw/"):
        return None
    rest = unquote(path[len("/output/raw/"):])
    segment = rest.split("/", 1)[0]
    for tid in task_map:
        if segment.startswith(tid.replace("-", "_")):
            return tid
    return None


def parse_task_ids(data: object) -> list[str]:
    if not isinstance(data, dict):
        return []
    raw = data.get("task_ids")
    ids: list[str] = []
    if isinstance(raw, list):
        ids.extend(x for x in raw if isinstance(x, str) and x)
    single = data.get("task_id")
    if isinstance(single, str) and single and single not in ids:
        ids.append(single)
    return ids


def create_app(service: MultiCardService, settings: Settings, proxy_client: httpx.AsyncClient | None = None) -> FastAPI:
    owns_proxy = proxy_client is None
    if proxy_client is None:
        proxy_client = httpx.AsyncClient(
            timeout=None,
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=32),
            follow_redirects=False,
        )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await service.start()
        try:
            yield
        finally:
            await service.aclose()
            if owns_proxy:
                await proxy_client.aclose()

    app = FastAPI(title="MinerU Multicard Controller", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.service = service
    app.state.settings = settings
    app.state.proxy_client = proxy_client

    def _public_health() -> dict:
        h = service.health()
        cards = []
        for c in h["cards"]:
            cards.append({
                "gpu": c["gpu"],
                "model_state": c["model_state"],
                "active": c["active"],
                "running_tasks": c.get("running_tasks", c["active"]),
                "queued_tasks": c.get("queued_tasks", 0),
                "inflight": c.get("inflight", 0),
                "lease": c["lease"],
                "last_error": c["last_error"],
            })
        h["cards"] = cards
        return h

    @app.get("/health")
    async def health():
        return JSONResponse(_public_health())

    def _control_token_ok(request: Request) -> bool:
        # 只接受控制器专用令牌；单卡控制令牌不能触发跨卡卸载/读取聚合状态
        expected = settings.status_token
        got = request.headers.get("x-control-token") or ""
        if not expected or not got:
            return False
        return secrets.compare_digest(got, expected)

    @app.get("/control/health")
    async def control_health(request: Request):
        if not _control_token_ok(request):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        h = service.health()
        h["model_loaded"] = any(c["model_state"] in ("ready", "loading", "loaded_hot") for c in h["cards"])
        h["active_requests"] = h.get("serving", 0)
        h["waiting_requests"] = h.get("waiting", 0)
        return JSONResponse(h)

    @app.post("/control/unload")
    async def control_unload(request: Request, force: bool = False):
        if not _control_token_ok(request):
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
        gpus: set[int] | None = None
        raw_body = await request.body()
        if len(raw_body) > 4096:
            return JSONResponse({"ok": False, "error": "payload_too_large"}, status_code=400)
        if raw_body:
            try:
                payload = json.loads(raw_body)
            except Exception:
                return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)
            if not isinstance(payload, dict):
                return JSONResponse({"ok": False, "error": "invalid_payload"}, status_code=400)
            if "gpus" in payload:
                raw_gpus = payload.get("gpus")
                if (
                    not isinstance(raw_gpus, list)
                    or not raw_gpus
                    or any(isinstance(g, bool) or not isinstance(g, int) or g < 0 for g in raw_gpus)
                ):
                    return JSONResponse({"ok": False, "error": "invalid_gpus"}, status_code=400)
                gpus = set(raw_gpus)
                unknown = sorted(g for g in gpus if g not in service.cards)
                if unknown:
                    return JSONResponse({"ok": False, "error": "unknown_gpu", "gpus": unknown}, status_code=400)
        status_code, body = await service.unload_all(force=force, gpus=gpus)
        return JSONResponse(body, status_code=status_code)

    @app.get("/status")
    async def status(request: Request):
        expected = settings.status_token
        got = request.headers.get("x-controller-token") or ""
        import secrets
        if not expected or not got or not secrets.compare_digest(got, expected):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        body = service.health()
        body["server_id"] = service.config.server_id
        body["epoch"] = service.config.epoch
        body["revision"] = service.config.revision
        body["config_updated_at"] = service.config.updated_at
        body["task_map_size"] = len(service.task_map)
        return JSONResponse(body)

    @app.get("/api/tasks")
    async def list_tasks(request: Request):
        tasks: list[dict] = []
        seen: set[str] = set()
        errors = 0
        total_workers = 0
        for card in service.cards.values():
            for worker_idx, worker in enumerate(card.spec.worker_specs()):
                total_workers += 1
                try:
                    r = await proxy_client.get(
                        f"{worker.api_url}/api/tasks",
                        headers={"Accept-Encoding": "identity"},
                        timeout=httpx.Timeout(connect=3.0, read=15.0, write=5.0, pool=3.0),
                    )
                    data = r.json() if r.status_code == 200 else None
                except Exception:
                    errors += 1
                    continue
                if not isinstance(data, list):
                    errors += 1
                    continue
                for task in data:
                    if not isinstance(task, dict):
                        continue
                    tid = task.get("task_id")
                    if isinstance(tid, str) and tid:
                        service.map_task(tid, card.spec.gpu, worker_idx)
                        if tid not in seen:
                            seen.add(tid)
                            tasks.append(task)
        if total_workers == 0 or errors == total_workers:
            return JSONResponse({"error": "upstream_unreachable"}, status_code=503)
        return JSONResponse(tasks)

    async def _forward(card: CardState, request: Request, path: str, body: bytes, read_timeout: float,
                       query: str | None = None, spec=None) -> tuple[Response, httpx.Response | None]:
        target = spec if spec is not None else card.spec
        url = f"{target.api_url}{path}"
        raw_query = request.url.query if query is None else query
        if raw_query:
            url += "?" + raw_query
        headers = {}
        for k, v in request.headers.items():
            lk = k.lower()
            if lk in HOP_HEADERS or lk.startswith("x-aster-") or lk in ("x-agent-token", "x-node-token"):
                continue
            headers[k] = v
        headers["Accept-Encoding"] = "identity"
        try:
            r = await proxy_client.request(
                request.method,
                url,
                content=body,
                headers=headers,
                timeout=httpx.Timeout(connect=5.0, read=read_timeout, write=max(60.0, min(read_timeout, 900.0)), pool=10.0),
            )
        except httpx.TimeoutException:
            return JSONResponse({"error": "upstream_timeout"}, status_code=504), None
        except Exception as exc:  # noqa: BLE001
            log.warning("forward to gpu %s failed: %s", card.spec.gpu, type(exc).__name__)
            return JSONResponse({"error": "upstream_unreachable"}, status_code=502), None
        resp_headers = {}
        for k, v in r.headers.items():
            lk = k.lower()
            if lk in HOP_HEADERS or lk in ("content-encoding", "content-length"):
                continue
            resp_headers[k] = v
        resp = Response(
            content=r.content,
            status_code=r.status_code,
            headers=resp_headers,
            media_type=r.headers.get("content-type"),
        )
        return resp, r

    def _forward_headers(card: CardState, request: Request, path: str, spec=None) -> tuple[str, dict[str, str]]:
        target = spec if spec is not None else card.spec
        url = f"{target.api_url}{path}"
        if request.url.query:
            url += "?" + request.url.query
        headers = {}
        for k, v in request.headers.items():
            lk = k.lower()
            if lk in HOP_HEADERS or lk.startswith("x-aster-") or lk in ("x-agent-token", "x-node-token"):
                continue
            headers[k] = v
        headers["Accept-Encoding"] = "identity"
        placement_id = request.headers.get("x-aster-placement-id")
        if placement_id and settings.center_placement:
            headers["X-Mineru-Placement-Id"] = placement_id
        return url, headers

    async def _guarded_request_stream(request: Request):
        """客户端请求体流：空闲超时 + 总时限，避免 slowloris 长时间占用卡名额。"""
        idle = max(1.0, float(settings.body_idle_timeout_s))
        deadline = time.monotonic() + max(60.0, float(settings.body_total_timeout_s))
        it = request.stream().__aiter__()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("request_body_total_timeout")
            try:
                chunk = await asyncio.wait_for(it.__anext__(), timeout=min(idle, remaining))
            except StopAsyncIteration:
                break
            yield chunk

    async def _forward_upload_stream(card: CardState, request: Request, path: str,
                                     spec=None) -> tuple[Response, httpx.Response | None]:
        """upload_with_progress：请求体流式转发，响应为小 JSON（需解析 task_ids/注册对象）。"""
        url, headers = _forward_headers(card, request, path, spec=spec)
        timeout = httpx.Timeout(connect=5.0, read=settings.forward_timeout_s, write=settings.forward_timeout_s, pool=10.0)
        req = proxy_client.build_request(request.method, url, headers=headers, content=_guarded_request_stream(request), timeout=timeout)
        try:
            r = await proxy_client.send(req)
        except httpx.TimeoutException:
            return JSONResponse({"error": "upstream_timeout"}, status_code=504), None
        except Exception as exc:  # noqa: BLE001
            log.warning("forward to gpu %s failed: %s", card.spec.gpu, type(exc).__name__)
            return JSONResponse({"error": "upstream_unreachable"}, status_code=502), None
        resp_headers = {}
        for k, v in r.headers.items():
            lk = k.lower()
            if lk in HOP_HEADERS or lk in ("content-encoding", "content-length"):
                continue
            resp_headers[k] = v
        resp = Response(content=r.content, status_code=r.status_code, headers=resp_headers,
                        media_type=r.headers.get("content-type"))
        return resp, r

    async def _forward_file_parse_stream(card: CardState, request: Request, path: str, cleanup, spec=None):
        """file_parse：请求体和 ZIP 响应都流式转发；cleanup 幂等且保证执行（流未消费/取消也清理）。"""
        url, headers = _forward_headers(card, request, path, spec=spec)
        timeout = httpx.Timeout(connect=5.0, read=settings.forward_timeout_s, write=settings.forward_timeout_s, pool=10.0)
        cleanup_task = None
        cleanup_done = False

        async def _cleanup_once():
            nonlocal cleanup_task, cleanup_done
            if cleanup_done:
                return
            if cleanup_task is None:
                cleanup_task = asyncio.create_task(cleanup())
            try:
                await asyncio.shield(cleanup_task)
                cleanup_done = True
            except asyncio.CancelledError:
                raise
            except BaseException:
                cleanup_task = None
                raise

        r = None
        try:
            req = proxy_client.build_request(
                request.method, url, headers=headers, content=_guarded_request_stream(request), timeout=timeout
            )
            r = await proxy_client.send(req, stream=True)
        except httpx.TimeoutException:
            await _cleanup_once()
            return JSONResponse({"error": "upstream_timeout"}, status_code=504)
        except asyncio.CancelledError:
            await _cleanup_once()
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("forward to gpu %s failed: %s", card.spec.gpu, type(exc).__name__)
            await _cleanup_once()
            return JSONResponse({"error": "upstream_unreachable"}, status_code=502)
        try:
            resp_headers = {}
            for k, v in r.headers.items():
                lk = k.lower()
                if lk in HOP_HEADERS or lk in ("content-encoding", "content-length"):
                    continue
                resp_headers[k] = v

            async def _body():
                try:
                    async for chunk in r.aiter_raw():
                        yield chunk
                finally:
                    try:
                        await r.aclose()
                    finally:
                        await _cleanup_once()

            return StreamingResponse(
                _body(),
                status_code=r.status_code,
                headers=resp_headers,
                media_type=r.headers.get("content-type"),
                background=BackgroundTask(_cleanup_once),
            )
        except BaseException:
            if r is not None:
                try:
                    await r.aclose()
                except Exception:  # noqa: BLE001
                    pass
            await _cleanup_once()
            raise

    def _build_zip_from_dir(top_dir: Path, top: str) -> str | None:
        tmp_path = None
        try:
            fd, tmp_path = tempfile.mkstemp(prefix="mineru-static-", suffix=".zip")
            os.close(fd)
            base = top_dir.resolve()
            with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zf:
                if base.is_file():
                    zf.write(base, top)
                else:
                    for item in sorted(base.rglob("*")):
                        if not item.is_file() or item.is_symlink():
                            continue
                        try:
                            resolved = item.resolve()
                            resolved.relative_to(base)
                        except (OSError, ValueError):
                            continue
                        zf.write(resolved, f"{top}/{item.relative_to(base).as_posix()}")
            return tmp_path
        except Exception:
            if tmp_path and os.path.exists(tmp_path):
                os.unlink(tmp_path)
            return None

    def _safe_host_output_file(card: CardState, task_id: str, path: str) -> Path | None:
        if not path.startswith("/output/raw/"):
            return None
        raw = unquote(path[len("/output/raw/"):])
        parts = raw.split("/")
        if len(parts) < 2 or any(p in ("", ".", "..") or "\\" in p for p in parts):
            return None
        if not service.output_top_known(parts[0]):
            return None
        preferred = service.worker_spec_for_task(task_id, card)
        specs = list(card.spec.worker_specs())
        if preferred is not None:
            specs.sort(key=lambda sp: 0 if sp is preferred else 1)
        for sp in specs:
            host = sp.host_output_dir
            if not host:
                continue
            try:
                root = Path(host).resolve()
                raw_target = root.joinpath(*parts)
                target = raw_target.resolve()
                target.relative_to(root)
            except (OSError, ValueError):
                continue
            if raw_target.is_symlink() or not target.is_file():
                continue
            return target
        return None

    async def _local_zip_response(task_id: str) -> Response | None:
        top_dir = service.task_top_dir(task_id)
        top = service._task_top_rel(task_id)
        if top_dir is None or not top:
            return None
        tmp_path = await asyncio.to_thread(_build_zip_from_dir, top_dir, top)
        if not tmp_path:
            return None
        return FileResponse(
            tmp_path,
            media_type="application/zip",
            filename=f"{task_id}.zip",
            background=BackgroundTask(lambda p=tmp_path: os.path.exists(p) and os.unlink(p)),
        )

    async def _local_static_read(card: CardState, task_id: str, path: str, request: Request) -> Response | None:
        """容器停止/重启后从宿主机任务索引 + 输出目录提供只读查询与下载。"""
        if request.method not in ("GET", "HEAD"):
            return None
        rec = service.task_record(task_id)
        if rec is None:
            return None
        if TASK_DETAIL_PATH_RE.match(path):
            data = dict(rec)
            data["task_id"] = task_id
            links = await service.center_task_links(task_id)
            if links:
                data["_center"] = links
            return JSONResponse(content=data, status_code=200)
        if path == "/api/download_zip":
            return await _local_zip_response(task_id)
        m_dl = TASK_PATH_RE.match(path)
        if path.endswith("/download") and m_dl and unquote(m_dl.group(1)) == task_id:
            return await _local_zip_response(task_id)
        if path.startswith("/output/raw/"):
            target = _safe_host_output_file(card, task_id, path)
            if target is None:
                return None
            media_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            return FileResponse(
                str(target), media_type=media_type,
                headers={"Content-Disposition": "inline", "X-Content-Type-Options": "nosniff"},
            )
        return None

    async def _forward_task_read(card: CardState, request: Request, path: str, body: bytes,
                                 query: str | None = None, allow_touch: bool = False, spec=None) -> Response:
        """任务只读转发：在途计数期间不触发空闲卸载，避免大文件下载中途停容器。

        只有已确认归属该卡的任务读且返回 2xx 时才刷新 last_active；通用/未知路径探测不续命。
        """
        await service.begin_read(card.spec.gpu)
        touch = False
        try:
            resp, _ = await _forward(card, request, path, body, settings.forward_timeout_s, query=query, spec=spec)
            touch = bool(allow_touch and 200 <= resp.status_code < 300)
            return resp
        finally:
            await service.end_read(card.spec.gpu, touch=touch)

    def _primary_card() -> CardState:
        allowed = service.allowed_cards()
        if allowed:
            return allowed[0]
        return next(iter(service.cards.values()))

    async def _resolve_task_target(task_id: str):
        card = service.card_for_task(task_id)
        if card is not None:
            spec = service.worker_spec_for_task(task_id, card)
            if spec is not None:
                return card, spec
        for candidate in service.cards.values():
            for worker_idx, worker in enumerate(candidate.spec.worker_specs()):
                try:
                    r = await proxy_client.get(
                        f"{worker.api_url}/api/task/{quote(task_id, safe='')}",
                        headers={"Accept-Encoding": "identity"},
                        timeout=httpx.Timeout(connect=3.0, read=10.0, write=5.0, pool=3.0),
                    )
                    if r.status_code == 200:
                        service.map_task(task_id, candidate.spec.gpu, worker_idx)
                        return candidate, worker
                except Exception:
                    continue
        return None

    async def _aggregate_file_list() -> Response:
        entries: list[dict] = []
        seen: set[str] = set()
        ok_count = 0
        for card in service.cards.values():
            for worker in card.spec.worker_specs():
                try:
                    r = await proxy_client.get(
                        f"{worker.api_url}/api/file_list",
                        headers={"Accept-Encoding": "identity"},
                        timeout=httpx.Timeout(connect=3.0, read=15.0, write=5.0, pool=3.0),
                    )
                    data = r.json() if r.status_code == 200 else None
                except Exception:
                    continue
                if not isinstance(data, list):
                    continue
                ok_count += 1
                for entry in data:
                    if not isinstance(entry, dict):
                        continue
                    key = str(entry.get("taskId") or entry.get("name") or "")
                    if key and key not in seen:
                        seen.add(key)
                        entries.append(entry)
        if ok_count == 0:
            return JSONResponse({"error": "upstream_unreachable"}, status_code=503)
        return JSONResponse(entries)

    async def _broadcast(request: Request, path: str, body: bytes) -> Response:
        responses: list[Response] = []
        for card in service.cards.values():
            for worker in card.spec.worker_specs():
                resp, _ = await _forward(card, request, path, body, settings.forward_timeout_s, spec=worker)
                responses.append(resp)
        if not responses:
            return JSONResponse({"error": "no_cards_configured"}, status_code=503)
        for resp in responses:
            if resp.status_code < 400:
                return resp
        return responses[-1]

    @app.api_route("/{full_path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"])
    async def proxy(full_path: str, request: Request):
        path = "/" + full_path
        if path == "/" and request.method in ("GET", "HEAD"):
            # 引擎容器是 headless 且空闲会停止；根路径由控制器本地返回服务信息，
            # 避免中心 /ocr/mineru/ 入口因引擎未运行返回 502。
            h = service.health()
            return JSONResponse({
                "ok": True,
                "service": "mineru",
                "controller": "mineru-multicard",
                "version": __version__,
                "state": h.get("state"),
                "center_placement": bool(settings.center_placement),
                "health": "/ocr/mineru/health",
                "tasks": "/ocr/mineru/api/tasks",
            })
        body = None
        if path == "/api/queue/start":
            # 小请求：先读完（带空闲超时），再拿卡，避免 slowloris 占着卡名额
            try:
                body = await asyncio.wait_for(
                    request.body(), timeout=max(1.0, float(settings.body_idle_timeout_s))
                )
            except asyncio.TimeoutError:
                return JSONResponse({"error": "request_body_timeout"}, status_code=408)
        elif path not in WORK_PATHS:
            body = await request.body()

        # 1) 触发工作的路径：选卡/租约/加载后转发
        if path in WORK_PATHS and request.method == "POST":
            if not service.cards:
                return JSONResponse({"error": "no_cards_configured"}, status_code=503)
            placed = bool(settings.center_placement)
            if placed:
                try:
                    card = await service.acquire_for_placed_work(request.headers)
                except PlacementRejected as exc:
                    return JSONResponse(
                        {"error": "not_admitted", "executed": False, "placement_id": exc.placement_id},
                        status_code=exc.status_code,
                    )
                except ServiceError as exc:
                    return JSONResponse({"error": exc.code, "message": exc.message}, status_code=exc.status_code)
                except Exception:
                    return JSONResponse({"error": "adopt_unknown"}, status_code=503)
            else:
                try:
                    card = await service.acquire_for_work(prefer_existing=(path == "/api/queue/start"))
                except ServiceError as exc:
                    return JSONResponse({"error": exc.code, "message": exc.message}, status_code=exc.status_code)

            worker_idx = None
            cleanup_task = None

            async def _cleanup():
                nonlocal cleanup_task
                if cleanup_task is None:
                    async def _do_cleanup():
                        await service.release_inflight(card.spec.gpu)
                        if worker_idx is not None:
                            await service.release_worker_inflight(card.spec.gpu, worker_idx)
                        if placed:
                            await service.release_placement_ref(card.spec.gpu)

                    cleanup_task = asyncio.create_task(_do_cleanup())
                await asyncio.shield(cleanup_task)

            try:
                worker_idx = await service.acquire_worker(card)
            except ServiceError as exc:
                await _cleanup()
                return JSONResponse({"error": exc.code, "message": exc.message}, status_code=exc.status_code)
            except asyncio.CancelledError:
                # 请求在等待第二模型加载期间被客户端取消：必须回收 inflight/placement 引用
                await _cleanup()
                raise
            except Exception as exc:  # noqa: BLE001
                await _cleanup()
                log.warning("acquire worker failed gpu %s: %s", card.spec.gpu, type(exc).__name__)
                return JSONResponse({"error": "worker_unavailable"}, status_code=503)
            worker = card.spec.worker_specs()[worker_idx]

            if path == "/file_parse":
                return await _forward_file_parse_stream(card, request, path, _cleanup, spec=worker)
            if path == "/api/upload_with_progress":
                try:
                    resp, raw = await _forward_upload_stream(card, request, path, spec=worker)
                    if raw is not None and raw.status_code == 200:
                        try:
                            payload = raw.json()
                            ids = parse_task_ids(payload)
                        except Exception:
                            payload = None
                            ids = []
                        if ids:
                            await service.register_tasks(card.spec.gpu, ids, worker=worker_idx)
                        if placed and ids and isinstance(payload, dict):
                            placement_id = request.headers.get("x-aster-placement-id", "")
                            try:
                                mapped = await service.register_placement_objects(placement_id, ids)
                            except Exception as exc:  # noqa: BLE001
                                log.warning("register objects failed: %s", type(exc).__name__)
                                return JSONResponse({"error": "object_register_failed"}, status_code=503)
                            if not all(m.get("object_id") for m in mapped):
                                return JSONResponse({"error": "object_register_failed"}, status_code=503)
                            global_ids = [m["object_id"] for m in mapped]
                            payload = dict(payload)
                            payload["task_ids"] = global_ids
                            payload["object_ids"] = global_ids
                            payload["urls"] = [m["url"] for m in mapped]
                            payload["zip_ids"] = [m.get("zip_object_id", "") for m in mapped]
                            payload["zip_urls"] = [m.get("zip_url", "") for m in mapped]
                            return JSONResponse(payload, status_code=raw.status_code)
                    return resp
                finally:
                    await _cleanup()
            # /api/queue/start（小请求，body 已在拿卡前读取）
            try:
                resp, raw = await _forward(card, request, path, body, settings.forward_timeout_s, spec=worker)
                return resp
            finally:
                await _cleanup()

        # 2) 全局文件列表 / 全局写操作：聚合或广播到所有卡
        if path == "/api/file_list" and request.method in ("GET", "HEAD"):
            return await _aggregate_file_list()
        if path in BROADCAST_PATHS:
            return await _broadcast(request, path, body)

        # 3) 按 task_id 回原卡（状态、Markdown、下载、输出文件）
        task_id = extract_task_id(path, request.url.query)
        query_override: str | None = None
        if path == "/api/download_zip":
            raw_qsl = parse_qsl(request.url.query, keep_blank_values=True)
            object_vals = [v for k, v in raw_qsl if k == "object_id"]
            task_vals = [v for k, v in raw_qsl if k == "task_id"]
            if object_vals:
                raw_obj = object_vals[0]
                resolved = await service.resolve_object_reference(raw_obj)
                if not resolved:
                    return JSONResponse({"error": "unknown_object"}, status_code=400)
                if task_vals and task_vals[0] not in ("", raw_obj, resolved):
                    return JSONResponse({"error": "conflicting_locator"}, status_code=400)
                task_id = resolved
                kept = [(k, v) for k, v in raw_qsl if k not in ("object_id", "task_id")]
                kept.append(("task_id", resolved))
                query_override = urlencode(kept)
        if task_id and task_id.startswith("obj_"):
            task_id = await service.task_for_object_id(task_id) or task_id
        if not task_id:
            task_id = task_id_from_output_path(path, service.task_map)
        if not task_id and path.startswith("/output/raw/"):
            first = unquote(path[len("/output/raw/"):]).split("/", 1)[0]
            task_id = await service.task_for_output_top(first)
        if task_id:
            target = await _resolve_task_target(task_id)
            if target is not None:
                card, worker = target
                if request.method in ("GET", "HEAD"):
                    # 卡容器空闲停止时直接从宿主机持久状态/输出目录只读返回
                    if card.model_state == "idle":
                        local = await _local_static_read(card, task_id, path, request)
                        if local is not None:
                            return local
                    # 只允许真正任务作用域路由刷新空闲计时（query 注入 task_id 的任意路径不算）
                    path_task_id: str | None = None
                    m_path = TASK_PATH_RE.match(path) or TASK_ID_PATH_RE.match(path)
                    if m_path:
                        path_task_id = unquote(m_path.group(1))
                        if path_task_id.startswith("obj_"):
                            path_task_id = await service.task_for_object_id(path_task_id) or path_task_id
                    elif path == "/api/download_zip":
                        raw_qsl2 = parse_qsl(request.url.query, keep_blank_values=True)
                        if any(k in ("object_id", "task_id") for k, _v in raw_qsl2):
                            path_task_id = task_id
                    elif path.startswith("/output/raw/"):
                        top_seg = unquote(path[len("/output/raw/"):]).split("/", 1)[0]
                        top_tid = await service.task_for_output_top(top_seg)
                        if top_tid:
                            path_task_id = top_tid
                    owned = bool(
                        path_task_id
                        and path_task_id == task_id
                        and service.card_for_task(task_id) is card
                    )
                    resp = await _forward_task_read(
                        card, request, path, body, query=query_override, allow_touch=owned, spec=worker
                    )
                    if resp.status_code in (502, 503, 504):
                        local = await _local_static_read(card, task_id, path, request)
                        if local is not None:
                            return local
                else:
                    resp, _ = await _forward(card, request, path, body, settings.forward_timeout_s,
                                             query=query_override, spec=worker)
                m_detail = TASK_DETAIL_PATH_RE.match(path)
                if (
                    settings.center_placement
                    and request.method == "GET"
                    and m_detail is not None
                    and resp.status_code == 200
                ):
                    try:
                        data = json.loads(resp.body)
                    except Exception:
                        data = None
                    if isinstance(data, dict):
                        links = await service.center_task_links(unquote(m_detail.group(1)))
                        if links:
                            data["_center"] = links
                            return JSONResponse(content=data, status_code=200)
                return resp
            # 未知 task：若是只读 GET，依次试两张卡，返回第一个非 404
            if request.method in ("GET", "HEAD"):
                last_resp = None
                for candidate in service.cards.values():
                    for worker in candidate.spec.worker_specs():
                        resp = await _forward_task_read(candidate, request, path, body,
                                                        query=query_override, spec=worker)
                        if resp.status_code != 404:
                            return resp
                        last_resp = resp
                if last_resp is not None:
                    return last_resp

        if not service.cards:
            return JSONResponse({"error": "no_cards_configured"}, status_code=503)
        # 4) 其他只读 GET（download_file、find_pdf 等）：依次探测各卡，避免只落主卡
        if request.method in ("GET", "HEAD"):
            last_resp = None
            for candidate in service.cards.values():
                for worker in candidate.spec.worker_specs():
                    resp = await _forward_task_read(candidate, request, path, body, spec=worker)
                    if resp.status_code != 404:
                        return resp
                    last_resp = resp
            if last_resp is not None:
                return last_resp
        # 5) 其余接口：转发到主卡（无需加载/租约）
        card = _primary_card()
        resp, _ = await _forward(card, request, path, body, settings.forward_timeout_s)
        return resp

    return app
