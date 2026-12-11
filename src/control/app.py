"""控制口 FastAPI 应用与 uvicorn 启动器。

生产：控制口只发布到宿主机 127.0.0.1:5557 → 容器 7861；
控制口进程在容器内监听 0.0.0.0:7861（Docker 端口映射要求）。
业务口 7860/5555 不受影响。
"""
from __future__ import annotations

import secrets
import threading
import time
from typing import Awaitable, Callable, Optional

import uvicorn
from fastapi import Depends, FastAPI, Header
from fastapi.responses import JSONResponse
from loguru import logger

from .service import ControlService

AsyncRunner = Callable[[Awaitable], Awaitable]


class ControlAuthError(Exception):
    pass


def create_control_app(
    service: ControlService,
    token: str,
    runner: Optional[AsyncRunner] = None,
) -> FastAPI:
    """创建只包含 /control/* 的应用。

    runner 默认直接 await，便于单测；生产传入“调度到主事件循环”的 runner。
    """
    if not token:
        raise ValueError("control token is required")

    if runner is None:
        async def _direct_runner(coro):
            return await coro

        runner = _direct_runner

    app = FastAPI(
        title="MinerU Control",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        # Aster 契约要求不返回 3xx（含斜杠重定向）
        redirect_slashes=False,
    )

    async def require_token(x_control_token: Optional[str] = Header(default=None)) -> None:
        if not x_control_token or not secrets.compare_digest(x_control_token, token):
            raise ControlAuthError()

    @app.exception_handler(ControlAuthError)
    async def _auth_error_handler(request, exc):  # noqa: ANN001
        return JSONResponse(status_code=401, content={"ok": False, "error": "unauthorized"})

    @app.get("/control/health", dependencies=[Depends(require_token)])
    async def control_health():
        return JSONResponse(content=service.health())

    @app.post("/control/unload", dependencies=[Depends(require_token)])
    async def control_unload():
        try:
            result = await runner(service.unload())
        except Exception as exc:
            logger.exception("控制口 unload 执行失败")
            return JSONResponse(
                status_code=500,
                content={"ok": False, "error": "control_error", "message": str(exc)},
            )
        return JSONResponse(status_code=result.status_code, content=result.body)

    @app.post("/control/load", dependencies=[Depends(require_token)])
    async def control_load():
        try:
            result = await runner(service.load())
        except Exception as exc:
            logger.exception("控制口 load 执行失败")
            return JSONResponse(
                status_code=500,
                content={"ok": False, "error": "control_error", "message": str(exc)},
            )
        return JSONResponse(status_code=result.status_code, content=result.body)

    @app.get("/control/status", dependencies=[Depends(require_token)])
    async def control_status():
        body = service.health()
        body.update(
            {
                "last_load_ms": service.last_load_ms,
                "last_unload_at": service.last_unload_at,
                "engine_present": service.engine_present,
            }
        )
        return JSONResponse(content=body)

    return app


def start_control_server(
    service: ControlService,
    token: str,
    runner: AsyncRunner,
    host: str = "0.0.0.0",
    port: int = 7861,
) -> Optional[uvicorn.Server]:
    if not token:
        logger.warning("MINERU_CONTROL_TOKEN 未设置，控制口未启动（fail closed）")
        return None

    app = create_control_app(service, token=token, runner=runner)
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="mineru-control", daemon=True)
    thread.start()
    logger.info(f"OCR 控制口已启动: {host}:{port}")
    return server


def start_control_monitor(service, backend, interval: float = 1.0):
    """后台刷新 health 读取的引擎/显存缓存，保证 /control/health 快速返回。"""

    def _loop():
        while True:
            try:
                # 仅在 OCR 已加载时自动认领最大 GPU 进程，避免把其它域误认为 OCR
                auto_track = service.state == "loaded"
                service.update_cached(
                    gpu_mem_mb=backend.measure_gpu_mem_mb(auto_track=auto_track),
                    engine_present=backend.engine_loaded(),
                )
            except Exception as exc:
                logger.debug(f"OCR 控制面状态监控失败: {exc}")
            time.sleep(interval)

    thread = threading.Thread(
        target=_loop, name="mineru-control-monitor", daemon=True
    )
    thread.start()
    return thread
