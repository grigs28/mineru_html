"""MinerU 3.4.5 引擎适配：sleep/wake 优先，shutdown 兜底。

只在真实容器内使用；单测通过 engine_provider / measure_gpu /
preload / shutdown 注入假实现。
"""
from __future__ import annotations

import asyncio
import os
import time
from typing import Callable, Optional

from loguru import logger

from .service import UNLOAD_GPU_THRESHOLD_MB

SLEEP_TIMEOUT_S = 30.0
GPU_POLL_INTERVAL_S = 0.5


def _resolve_unload_mode(value: str | None = None) -> str:
    """卸载模式：shutdown（退出 EngineCore，显存全释放）或 sleep（vLLM sleep，秒级唤醒）。"""
    mode = (value if value is not None else os.getenv("MINERU_CONTROL_UNLOAD_MODE", "shutdown"))
    mode = str(mode or "shutdown").strip().lower()
    return "sleep" if mode == "sleep" else "shutdown"


async def _probe_sleeping(engine, timeout: float) -> Optional[bool]:
    """有界查询 is_sleeping；超时/异常返回 None，避免探针挂住 unload。"""
    if not hasattr(engine, "is_sleeping"):
        return False
    bound = max(0.1, min(timeout, SLEEP_TIMEOUT_S))
    try:
        return bool(await asyncio.wait_for(engine.is_sleeping(), timeout=bound))
    except asyncio.TimeoutError:
        logger.warning(f"查询 vLLM sleep 状态超时（{bound:.1f}s）")
        return None
    except Exception as exc:
        logger.warning(
            f"查询 vLLM sleep 状态失败: {type(exc).__name__}: {exc!r}"
        )
        return None


def _get_async_llm():
    """从 MinerU 3.4.5 的 ModelSingleton 中取 vLLM AsyncLLM。"""
    try:
        from mineru.backend.vlm.vlm_analyze import ModelSingleton
    except Exception:
        return None
    try:
        models = list(ModelSingleton()._models.values())
    except Exception:
        return None
    for predictor in models:
        handles = getattr(predictor, "_mineru_runtime_handles", None) or {}
        engine = handles.get("vllm_async_llm")
        if engine is None:
            client = getattr(predictor, "client", None)
            engine = getattr(client, "vllm_async_llm", None)
        if engine is not None:
            return engine
    return None


def _default_preload() -> None:
    from mineru.cli.vlm_preload import preload_vlm_model

    try:
        preload_vlm_model(model_kwargs={"enable_sleep_mode": True})
    except Exception as exc:  # sleep mode 不可用时退回普通预加载
        logger.warning(f"enable_sleep_mode 预加载失败，回退普通预加载: {exc}")
        preload_vlm_model()


def _default_shutdown() -> None:
    from mineru.backend.vlm.vlm_analyze import shutdown_cached_models

    shutdown_cached_models()


def _default_measure_gpu(auto_track: bool = False) -> Optional[int]:
    from .gpu import measure_engine_gpu_mem_mb

    return measure_engine_gpu_mem_mb(auto_track=auto_track)


def _default_process_present() -> bool:
    from .gpu import engine_process_present

    return engine_process_present()


class MinerU345Backend:
    def __init__(
        self,
        engine_provider: Optional[Callable[[], object]] = None,
        measure_gpu: Optional[Callable[..., Optional[int]]] = None,
        preload: Optional[Callable[[], None]] = None,
        shutdown: Optional[Callable[[], None]] = None,
        process_present: Optional[Callable[[], bool]] = None,
        unload_mode: Optional[str] = None,
    ):
        self._engine_provider = engine_provider or _get_async_llm
        self._measure_gpu = measure_gpu or _default_measure_gpu
        self._preload = preload or _default_preload
        self._shutdown = shutdown or _default_shutdown
        self._process_present = process_present or _default_process_present
        self._unload_mode = _resolve_unload_mode(unload_mode)

    def engine_loaded(self) -> bool:
        try:
            return self._engine_provider() is not None
        except Exception:
            return False

    def measure_gpu_mem_mb(self, auto_track: bool = False) -> Optional[int]:
        try:
            return self._measure_gpu(auto_track=auto_track)
        except TypeError:
            # 测试注入的 measure_gpu 可能只接受无参调用
            try:
                return self._measure_gpu()
            except Exception as exc:
                logger.warning(f"读取 OCR 引擎显存失败: {exc}")
                return None
        except Exception as exc:
            logger.warning(f"读取 OCR 引擎显存失败: {exc}")
            return None

    async def load_model(self, timeout: float) -> int:
        started = time.monotonic()
        engine = self._engine_provider()
        if engine is not None:
            sleeping = await _probe_sleeping(engine, timeout)
            if sleeping is None:
                raise RuntimeError("sleep_state_probe_timeout")
            if sleeping:
                await engine.wake_up()
            return int((time.monotonic() - started) * 1000)

        from .gpu import snapshot_gpu_pids, track_new_engine_pid

        before = snapshot_gpu_pids()
        await asyncio.wait_for(asyncio.to_thread(self._preload), timeout=timeout)
        # 只记录加载期间新出现的 GPU 进程，避免把其它域的进程误认为引擎
        track_new_engine_pid(before)
        return int((time.monotonic() - started) * 1000)

    async def unload_model(self, timeout: float) -> int:
        if self._unload_mode == "shutdown":
            # 全释放：退出 EngineCore 子进程（主进程/任务记录保留），下次 load 冷加载
            await asyncio.wait_for(asyncio.to_thread(self._shutdown), timeout=timeout)
            gpu = await self._wait_gpu_released(timeout)
            from .gpu import reset_engine_pid

            reset_engine_pid()
            return gpu

        engine = self._engine_provider()
        if engine is None:
            gpu = await asyncio.to_thread(self.measure_gpu_mem_mb)
            if gpu is not None and gpu < UNLOAD_GPU_THRESHOLD_MB:
                return int(gpu)
            # 有残留显存或无法测量：bounded shutdown + 进程确认，不能把 None 当 0
            await asyncio.wait_for(asyncio.to_thread(self._shutdown), timeout=timeout)
            return await self._wait_gpu_released(timeout)

        # 有界查询 is_sleeping：探针超时/异常时直接走 shutdown，避免挂住 unload。
        sleeping = await _probe_sleeping(engine, timeout)
        if sleeping is True:
            gpu = await asyncio.to_thread(self.measure_gpu_mem_mb)
            if gpu is not None and gpu < UNLOAD_GPU_THRESHOLD_MB:
                logger.info(f"vLLM 已处于 sleep，OCR 引擎显存 {gpu} MB，跳过重复 sleep")
                return int(gpu)
            logger.warning(f"vLLM 已处于 sleep 但显存仍为 {gpu} MB，降级 shutdown")
        elif sleeping is False:
            # 优先 sleep：保留引擎，唤醒秒级
            try:
                await asyncio.wait_for(
                    engine.sleep(level=1), timeout=min(timeout, SLEEP_TIMEOUT_S)
                )
                gpu = await asyncio.to_thread(self.measure_gpu_mem_mb)
                if gpu is not None and gpu < UNLOAD_GPU_THRESHOLD_MB:
                    logger.info(f"vLLM sleep 完成，OCR 引擎显存 {gpu} MB")
                    return int(gpu)
                logger.warning(f"sleep 后显存仍为 {gpu} MB，降级 shutdown")
            except Exception as exc:
                logger.warning(
                    f"vLLM sleep 卸载失败，降级 shutdown: "
                    f"{type(exc).__name__}: {exc!r}"
                )
        else:
            logger.warning("vLLM sleep 状态未知（探针超时/异常），跳过 sleep，直接 shutdown")

        # 兜底：退出 EngineCore，彻底释放
        await asyncio.wait_for(asyncio.to_thread(self._shutdown), timeout=timeout)
        gpu = await self._wait_gpu_released(timeout)
        # EngineCore 已退出，清除 PID 指纹，避免宿主 PID 复用被误认
        from .gpu import reset_engine_pid

        reset_engine_pid()
        return gpu

    async def _wait_gpu_released(self, timeout: float) -> int:
        deadline = time.monotonic() + timeout
        gpu = await asyncio.to_thread(self.measure_gpu_mem_mb)
        while gpu is not None and gpu >= UNLOAD_GPU_THRESHOLD_MB and time.monotonic() < deadline:
            await asyncio.sleep(GPU_POLL_INTERVAL_S)
            gpu = await asyncio.to_thread(self.measure_gpu_mem_mb)

        # 显存数字可能来自其它域（如 PaddleOCR）；shutdown 后以本容器内
        # VLLM::EngineCore 进程是否仍在为准，避免把别人的显存误判为残留。
        try:
            present = bool(self._process_present())
        except Exception:
            present = True
        if not present:
            from .gpu import reset_engine_pid

            reset_engine_pid()
            return 0

        if gpu is None:
            # 显存查询失败且无法确认引擎进程已退出：fail closed
            raise RuntimeError("gpu_measure_unavailable")

        return int(gpu)


# ── MinerU 4.x 适配 ─────────────────────────────────────────────────

def _get_async_llm_444():
    """从 MinerU 4.x 缓存句柄中取 vLLM AsyncLLM。

    兼容两种句柄：
    - RuntimeHandle：`_predictor`（MinerUClient）→ `.client.vllm_async_llm`
    - AsyncVlmPredictor（原生异步）：`_runtime_handle` → RuntimeHandle
    """
    try:
        from mineru.model.vlm.runtime import ModelSingleton
    except Exception:
        return None
    try:
        models = list(ModelSingleton()._models.values())
    except Exception:
        return None
    for handle in models:
        inner = getattr(handle, "_runtime_handle", None)
        if inner is not None:
            handle = inner
        predictor = getattr(handle, "_predictor", None) or getattr(handle, "predictor", None)
        if predictor is None:
            predictor = handle
        for obj in (getattr(predictor, "client", None), predictor, handle):
            engine = getattr(obj, "vllm_async_llm", None) if obj is not None else None
            if engine is not None:
                return engine
    return None


def _ensure_sleep_mode_444() -> None:
    """让解析路径与预加载使用相同缓存键（都带 enable_sleep_mode=True）。

    MinerU 上游解析入口（client.get_vlm_predictor）只传 max_concurrency，
    而缓存键由全部 kwargs 的指纹决定；若预加载额外传 enable_sleep_mode，
    解析会再建一个未开 sleep 的引擎（显存翻倍）。给 ModelSingleton.get_model
    打幂等补丁，让 vLLM 分支统一注入 enable_sleep_mode=True。
    """
    from mineru.model.vlm.runtime import ModelSingleton

    original = ModelSingleton.get_model
    if getattr(original, "_mineru_sleep_patch", False):
        return

    def _get_model_with_sleep(self, backend, model_path, server_url, **kwargs):
        if backend in ("vllm-engine", "vllm-async-engine"):
            kwargs.setdefault("enable_sleep_mode", True)
        return original(self, backend, model_path, server_url, **kwargs)

    _get_model_with_sleep._mineru_sleep_patch = True
    ModelSingleton.get_model = _get_model_with_sleep


def _default_preload_444() -> None:
    """4.x：用与解析相同缓存键预加载 vLLM 引擎，并开启 sleep mode。"""
    from mineru.config import get_config
    from mineru.model.vlm.runtime import ModelSingleton
    from mineru.model.vlm.selector import get_vlm_engine

    settings = get_config().model.vlm
    if settings.server_url:
        from mineru.model.vlm.client import get_vlm_predictor

        get_vlm_predictor(settings)
        return

    engine = get_vlm_engine(settings.engine, is_async=True)
    if engine not in ("vllm-async-engine", "vllm-engine"):
        # 非 vLLM 引擎不支持 sleep mode，走普通预加载
        from mineru.model.vlm.client import get_vlm_predictor

        get_vlm_predictor(settings)
        return
    _ensure_sleep_mode_444()
    # 参数必须与解析路径完全一致（client.get_vlm_predictor 只传 max_concurrency），
    # 否则缓存键不同会再建一个引擎
    ModelSingleton().get_model(
        engine,
        None,
        None,
        max_concurrency=settings.max_concurrency,
        enable_sleep_mode=True,
    )


def _default_shutdown_444() -> None:
    from mineru.model.vlm.runtime import shutdown_cached_models

    shutdown_cached_models()


class MinerU444Backend:
    """MinerU 4.x 控制后端：sleep/wake 优先，shutdown + 懒加载兜底。"""

    def __init__(
        self,
        engine_provider: Optional[Callable[[], object]] = None,
        measure_gpu: Optional[Callable[..., Optional[int]]] = None,
        preload: Optional[Callable[[], None]] = None,
        shutdown: Optional[Callable[[], None]] = None,
        process_present: Optional[Callable[[], bool]] = None,
        unload_mode: Optional[str] = None,
    ):
        self._engine_provider = engine_provider or _get_async_llm_444
        self._measure_gpu = measure_gpu or _default_measure_gpu
        self._preload = preload or _default_preload_444
        self._shutdown = shutdown or _default_shutdown_444
        self._process_present = process_present or _default_process_present
        self._unload_mode = _resolve_unload_mode(unload_mode)

    def engine_loaded(self) -> bool:
        try:
            return self._engine_provider() is not None
        except Exception:
            return False

    def measure_gpu_mem_mb(self, auto_track: bool = False) -> Optional[int]:
        try:
            return self._measure_gpu(auto_track=auto_track)
        except TypeError:
            try:
                return self._measure_gpu()
            except Exception as exc:
                logger.warning(f"读取 OCR 引擎显存失败: {exc}")
                return None
        except Exception as exc:
            logger.warning(f"读取 OCR 引擎显存失败: {exc}")
            return None

    async def load_model(self, timeout: float) -> int:
        started = time.monotonic()
        engine = self._engine_provider()
        if engine is not None:
            sleeping = await _probe_sleeping(engine, timeout)
            if sleeping is None:
                raise RuntimeError("sleep_state_probe_timeout")
            if sleeping:
                await engine.wake_up()
            return int((time.monotonic() - started) * 1000)

        from .gpu import snapshot_gpu_pids, track_new_engine_pid

        before = snapshot_gpu_pids()
        await asyncio.wait_for(asyncio.to_thread(self._preload), timeout=timeout)
        # 只记录加载期间新出现的 GPU 进程，避免把其它域的进程误认为引擎
        track_new_engine_pid(before)
        return int((time.monotonic() - started) * 1000)

    async def unload_model(self, timeout: float) -> int:
        if self._unload_mode == "shutdown":
            # 全释放：退出 EngineCore 子进程（主进程/任务记录保留），下次 load 冷加载
            await asyncio.wait_for(asyncio.to_thread(self._shutdown), timeout=timeout)
            gpu = await self._wait_gpu_released(timeout)
            from .gpu import reset_engine_pid

            reset_engine_pid()
            return gpu

        engine = self._engine_provider()
        if engine is None:
            gpu = await asyncio.to_thread(self.measure_gpu_mem_mb)
            if gpu is not None and gpu < UNLOAD_GPU_THRESHOLD_MB:
                return int(gpu)
            # 有残留显存或无法测量：bounded shutdown + 进程确认，不能把 None 当 0
            await asyncio.wait_for(asyncio.to_thread(self._shutdown), timeout=timeout)
            return await self._wait_gpu_released(timeout)

        # 有界查询 is_sleeping：探针超时/异常时直接走 shutdown，避免挂住 unload。
        sleeping = await _probe_sleeping(engine, timeout)
        if sleeping is True:
            gpu = await asyncio.to_thread(self.measure_gpu_mem_mb)
            if gpu is not None and gpu < UNLOAD_GPU_THRESHOLD_MB:
                logger.info(f"vLLM 已处于 sleep，OCR 引擎显存 {gpu} MB，跳过重复 sleep")
                return int(gpu)
            logger.warning(f"vLLM 已处于 sleep 但显存仍为 {gpu} MB，降级 shutdown")
        elif sleeping is False:
            try:
                await asyncio.wait_for(
                    engine.sleep(level=1), timeout=min(timeout, SLEEP_TIMEOUT_S)
                )
                gpu = await asyncio.to_thread(self.measure_gpu_mem_mb)
                if gpu is not None and gpu < UNLOAD_GPU_THRESHOLD_MB:
                    logger.info(f"vLLM sleep 完成，OCR 引擎显存 {gpu} MB")
                    return int(gpu)
                logger.warning(f"sleep 后显存仍为 {gpu} MB，降级 shutdown")
            except Exception as exc:
                logger.warning(
                    f"vLLM sleep 卸载失败，降级 shutdown: "
                    f"{type(exc).__name__}: {exc!r}"
                )
        else:
            logger.warning("vLLM sleep 状态未知（探针超时/异常），跳过 sleep，直接 shutdown")

        await asyncio.wait_for(asyncio.to_thread(self._shutdown), timeout=timeout)
        gpu = await self._wait_gpu_released(timeout)
        from .gpu import reset_engine_pid

        reset_engine_pid()
        return gpu

    async def _wait_gpu_released(self, timeout: float) -> int:
        deadline = time.monotonic() + timeout
        gpu = await asyncio.to_thread(self.measure_gpu_mem_mb)
        while gpu is not None and gpu >= UNLOAD_GPU_THRESHOLD_MB and time.monotonic() < deadline:
            await asyncio.sleep(GPU_POLL_INTERVAL_S)
            gpu = await asyncio.to_thread(self.measure_gpu_mem_mb)

        if gpu is None:
            # 显存查询失败：只有确认 EngineCore 进程已退出才认为释放；
            # 否则必须报错（fail closed），不能把故障当成 0 MB。
            try:
                present = bool(self._process_present())
            except Exception:
                present = True
            if present:
                raise RuntimeError("gpu_measure_unavailable")
            return 0
        # 数值证据优先：仍有残留时由 service 报错，不使用进程名扫描覆盖
        return int(gpu)


def create_mineru_backend():
    """按当前安装的 MinerU 主版本选择 3.4.5 / 4.x 控制后端。"""
    try:
        import mineru.version as _v

        if int(str(_v.__version__).split(".", 1)[0]) >= 4:
            return MinerU444Backend()
    except Exception:
        pass
    return MinerU345Backend()
