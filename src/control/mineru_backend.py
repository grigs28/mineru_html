"""MinerU 3.4.5 引擎适配：sleep/wake 优先，shutdown 兜底。

只在真实容器内使用；单测通过 engine_provider / measure_gpu /
preload / shutdown 注入假实现。
"""
from __future__ import annotations

import asyncio
import time
from typing import Callable, Optional

from loguru import logger

from .service import UNLOAD_GPU_THRESHOLD_MB

SLEEP_TIMEOUT_S = 30.0
GPU_POLL_INTERVAL_S = 0.5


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
    ):
        self._engine_provider = engine_provider or _get_async_llm
        self._measure_gpu = measure_gpu or _default_measure_gpu
        self._preload = preload or _default_preload
        self._shutdown = shutdown or _default_shutdown
        self._process_present = process_present or _default_process_present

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
            sleeping = False
            if hasattr(engine, "is_sleeping"):
                sleeping = bool(await engine.is_sleeping())
            if sleeping:
                await engine.wake_up()
            return int((time.monotonic() - started) * 1000)

        await asyncio.wait_for(asyncio.to_thread(self._preload), timeout=timeout)
        # 新引擎的 host PID 无法直接映射，由服务层 auto_track 记录最大 GPU 进程
        from .gpu import reset_engine_pid

        reset_engine_pid()
        return int((time.monotonic() - started) * 1000)

    async def unload_model(self, timeout: float) -> int:
        engine = self._engine_provider()
        if engine is None:
            return int(self.measure_gpu_mem_mb() or 0)

        # 先确认是否已经处于 sleep：vLLM 0.21 对已 sleeping 的引擎重复 sleep
        # 可能触发 CuMemAllocator 状态错误（异常消息为空），这里直接返回/跳过。
        sleeping = False
        if hasattr(engine, "is_sleeping"):
            try:
                sleeping = bool(await engine.is_sleeping())
            except Exception as exc:
                logger.warning(
                    f"查询 vLLM sleep 状态失败，按未睡眠处理: "
                    f"{type(exc).__name__}: {exc!r}"
                )

        if sleeping:
            gpu = await asyncio.to_thread(self.measure_gpu_mem_mb)
            if gpu is not None and gpu < UNLOAD_GPU_THRESHOLD_MB:
                logger.info(f"vLLM 已处于 sleep，OCR 引擎显存 {gpu} MB，跳过重复 sleep")
                return int(gpu)
            logger.warning(f"vLLM 已处于 sleep 但显存仍为 {gpu} MB，降级 shutdown")
        else:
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

        if gpu is None:
            # 显存查询失败：只有确认 EngineCore 进程已退出才认为释放；
            # 否则必须报错，不能把故障当成 0 MB（fail closed）。
            try:
                present = bool(self._process_present())
            except Exception:
                present = True
            if present:
                raise RuntimeError("gpu_measure_unavailable")
            return 0

        return int(gpu)
