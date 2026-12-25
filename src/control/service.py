"""控制面状态机：健康状态、卸载/加载、在途与排队计数。

本模块不依赖 FastAPI 或 MinerU，便于单测。真正的引擎操作由
``backend`` 注入（见 ``mineru_backend.py``）。

Aster 契约要点：
- busy = active_requests > 0 或 waiting_requests > 0 → 409
- unload 同步完成 200；超过 sync_timeout 未完成 → 202 unloading
- load 返回实际 load_ms
- health 只读缓存，必须快速返回
"""
from __future__ import annotations

import asyncio
import os
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional, Protocol

UNLOAD_GPU_THRESHOLD_MB = 1024
DEFAULT_SYNC_UNLOAD_TIMEOUT_S = 55.0
# 冷加载 vLLM（含 torch.compile / CUDA graph / JIT kernel warmup）实测可达 200s+；
# 默认 300s 且允许通过 MINERU_CONTROL_LOAD_TIMEOUT_S 调整，避免首次加载/第二模型加载被误杀。
DEFAULT_LOAD_TIMEOUT_S = max(60.0, float(os.getenv("MINERU_CONTROL_LOAD_TIMEOUT_S", "300")))

VALID_STATES = {"loaded", "unloaded", "loading", "unloading", "error"}


class ControlNotReady(RuntimeError):
    """严格让卡模式下控制面拒绝业务请求（模型未加载/加载失败）。

    ``code`` 直接作为对外错误码返回（如 ``control_unloaded``）。
    """

    def __init__(self, code: str = "control_unloaded"):
        super().__init__(code)
        self.code = code


class ControlBackend(Protocol):
    """控制面所需的最小引擎接口。"""

    def engine_loaded(self) -> bool:
        ...

    def measure_gpu_mem_mb(self, auto_track: bool = False) -> Optional[int]:
        ...

    async def load_model(self, timeout: float) -> int:
        ...

    async def unload_model(self, timeout: float) -> int:
        ...


@dataclass
class ControlResult:
    status_code: int
    body: dict


class ControlService:
    def __init__(
        self,
        backend: ControlBackend,
        waiting_provider: Optional[Callable[[], int]] = None,
        initial_state: str = "unloaded",
        auto_load: bool = False,
    ):
        if initial_state not in VALID_STATES:
            raise ValueError(f"invalid control state: {initial_state}")
        self.backend = backend
        self.waiting_provider = waiting_provider or (lambda: 0)
        self.auto_load = auto_load
        self.state = initial_state
        self.gpu_mem_mb: Optional[int] = 0
        self.engine_present = False
        self.active_requests = 0
        self.last_load_ms: Optional[int] = None
        self.last_unload_at: Optional[float] = None
        self.last_error: Optional[str] = None

        self._counter_lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._async_lock: Optional[asyncio.Lock] = None
        self._unload_done: Optional[asyncio.Event] = None
        self._background_unload: Optional[asyncio.Task] = None

    # ── 跨线程只读状态 ──────────────────────────────────────────────

    def health(self) -> dict:
        """返回契约字段；只读缓存，不触发引擎/显存查询。"""
        with self._state_lock:
            state = self.state
            gpu = self.gpu_mem_mb
            engine_present = self.engine_present
            last_error = self.last_error
        waiting = self._waiting_requests()
        active = self._active_requests()
        model_loaded = bool(
            state == "loaded"
            and engine_present
            and (gpu is None or gpu > UNLOAD_GPU_THRESHOLD_MB)
        )
        body = {
            "ok": state != "error",
            "model_loaded": model_loaded,
            "model": "mineru",
            "state": state,
            "gpu_mem_mb": int(gpu or 0),
            "active_requests": active,
            "waiting_requests": waiting,
        }
        if last_error:
            body["error"] = last_error
        return body

    def update_cached(self, gpu_mem_mb: Optional[int] = None,
                      engine_present: Optional[bool] = None) -> None:
        """后台监控线程调用，刷新 health 读取的缓存。"""
        with self._state_lock:
            if gpu_mem_mb is not None:
                self.gpu_mem_mb = gpu_mem_mb
            if engine_present is not None:
                self.engine_present = engine_present

    def set_state(self, state: str, error: Optional[str] = None) -> None:
        """启动/预加载阶段由主流程更新状态。"""
        self._set_state(state, error)

    def begin_request(self) -> None:
        with self._counter_lock:
            self.active_requests += 1

    def _end_request(self) -> None:
        with self._counter_lock:
            if self.active_requests > 0:
                self.active_requests -= 1

    async def after_parse(self) -> None:
        self._end_request()

    async def before_parse(self) -> None:
        """业务请求入口：计数、等待卸载结束、必要时自动加载。"""
        self._ensure_async_primitives()
        self.begin_request()
        try:
            if self.state == "unloading":
                await self._unload_done.wait()
            if self.state != "loaded":
                if not self.auto_load:
                    # 严格让卡模式：业务流量不得绕过 Aster 租约把模型重新拉起；
                    # 只有持令牌的 /control/load 才能恢复。
                    raise ControlNotReady("control_unloaded")
                result = await self.load()
                if result.status_code != 200:
                    raise ControlNotReady(result.body.get("error", "load_failed"))
        except Exception:
            self._end_request()
            raise

    # ── unload ──────────────────────────────────────────────────────

    async def unload(self, sync_timeout: float = DEFAULT_SYNC_UNLOAD_TIMEOUT_S) -> ControlResult:
        self._ensure_async_primitives()

        if self.state == "unloading":
            return ControlResult(202, {"ok": True, "state": "unloading"})

        async with self._async_lock:
            with self._state_lock:
                state = self.state
                engine_present = self.engine_present
            if state == "unloaded":
                gpu = self._safe_measure_gpu()
                self.update_cached(gpu_mem_mb=gpu, engine_present=engine_present)
                return ControlResult(
                    200,
                    {"ok": True, "already": True, "gpu_mem_mb": int(gpu or 0)},
                )

            active = self._active_requests()
            waiting = self._waiting_requests()
            if active > 0 or waiting > 0:
                return ControlResult(
                    409,
                    {
                        "ok": False,
                        "error": "busy",
                        "active_requests": active,
                        "waiting_requests": waiting,
                    },
                )

            self._set_state("unloading")
            self._unload_done.clear()
            task = asyncio.create_task(self._run_unload())
            try:
                gpu = await asyncio.wait_for(asyncio.shield(task), timeout=sync_timeout)
            except asyncio.TimeoutError:
                self._background_unload = task
                task.add_done_callback(self._on_background_unload_done)
                return ControlResult(202, {"ok": True, "state": "unloading"})
            except Exception as exc:
                self._set_state("error", str(exc))
                self._unload_done.set()
                return ControlResult(
                    500,
                    {"ok": False, "error": "unload_failed", "message": str(exc)},
                )

            self._finish_unload(gpu)
            return ControlResult(
                200,
                {"ok": True, "released": True, "gpu_mem_mb": int(gpu or 0)},
            )

    async def _run_unload(self) -> int:
        gpu = await self.backend.unload_model(timeout=DEFAULT_SYNC_UNLOAD_TIMEOUT_S)
        engine_present = self.backend.engine_loaded()
        self.update_cached(gpu_mem_mb=gpu, engine_present=engine_present)
        if gpu is None:
            if engine_present:
                raise RuntimeError("gpu_measure_unavailable")
            gpu = 0
        if gpu >= UNLOAD_GPU_THRESHOLD_MB:
            raise RuntimeError(f"gpu_mem_mb={gpu} still above threshold")
        return int(gpu)

    def _finish_unload(self, gpu: Optional[int]) -> None:
        with self._state_lock:
            self.state = "unloaded"
            self.gpu_mem_mb = int(gpu or 0)
            self.engine_present = bool(self.backend.engine_loaded())
            self.last_unload_at = time.time()
            self.last_error = None
        self._unload_done.set()

    def _on_background_unload_done(self, task: asyncio.Task) -> None:
        try:
            gpu = task.result()
        except Exception as exc:
            self._set_state("error", str(exc))
            self._unload_done.set()
        else:
            self._finish_unload(gpu)
        finally:
            self._background_unload = None

    # ── load ────────────────────────────────────────────────────────

    async def load(self, timeout: float = DEFAULT_LOAD_TIMEOUT_S) -> ControlResult:
        self._ensure_async_primitives()

        # 卸载进行中：先等它结束（与 before_parse 一致）
        if self.state == "unloading":
            await self._unload_done.wait()

        async with self._async_lock:
            with self._state_lock:
                state = self.state
                engine_present = self.engine_present
                gpu = self.gpu_mem_mb
            if state == "loaded" and engine_present and (
                gpu is None or gpu > UNLOAD_GPU_THRESHOLD_MB
            ):
                return ControlResult(200, {"ok": True, "already": True, "load_ms": 0})

            self._set_state("loading")
            started = time.monotonic()
            try:
                load_ms = await asyncio.wait_for(
                    self.backend.load_model(timeout=timeout), timeout=timeout
                )
            except Exception as exc:
                self._set_state("error", str(exc))
                return ControlResult(
                    500,
                    {"ok": False, "error": "load_failed", "message": str(exc)},
                )

            load_ms = int(load_ms if load_ms is not None else (time.monotonic() - started) * 1000)
            # 指纹已由后端在预加载后用差集记录；这里不再用“最大进程”兜底。
            # 测量失败时显式写 None（未知），不要用 update_cached 的忽略语义保留旧值。
            gpu = self._safe_measure_gpu(auto_track=False)
            engine_present = bool(self.backend.engine_loaded())
            with self._state_lock:
                self.gpu_mem_mb = gpu
                self.engine_present = engine_present
                self.state = "loaded"
                self.last_load_ms = load_ms
                self.last_error = None
            return ControlResult(
                200,
                {"ok": True, "loaded": True, "load_ms": load_ms},
            )

    # ── 内部工具 ────────────────────────────────────────────────────

    def _ensure_async_primitives(self) -> None:
        if self._async_lock is None:
            self._async_lock = asyncio.Lock()
            self._unload_done = asyncio.Event()
            self._unload_done.set()

    def _set_state(self, state: str, error: Optional[str] = None) -> None:
        with self._state_lock:
            self.state = state
            if error is not None:
                self.last_error = error

    def _active_requests(self) -> int:
        with self._counter_lock:
            return self.active_requests

    def _waiting_requests(self) -> int:
        try:
            return max(0, int(self.waiting_provider()))
        except Exception:
            return 0

    def _safe_measure_gpu(self, auto_track: bool = False) -> Optional[int]:
        try:
            return self.backend.measure_gpu_mem_mb(auto_track=auto_track)
        except TypeError:
            return self.backend.measure_gpu_mem_mb()
        except Exception:
            return None


_control_service: Optional[ControlService] = None


def set_control_service(service: Optional[ControlService]) -> None:
    global _control_service
    _control_service = service


def get_control_service() -> Optional[ControlService]:
    return _control_service
