"""MinerU 3.4.5 引擎后端适配测试（假引擎，不加载真实模型）。"""
import asyncio

from src.control.mineru_backend import MinerU345Backend


class FakeEngine:
    def __init__(self, sleeping=False):
        self.sleeping = sleeping
        self.sleep_calls = 0
        self.wake_calls = 0
        self.sleep_raises = False

    async def is_sleeping(self) -> bool:
        return self.sleeping

    async def sleep(self, level: int = 1) -> None:
        self.sleep_calls += 1
        if self.sleep_raises:
            raise RuntimeError("sleep boom")
        self.sleeping = True

    async def wake_up(self, tags=None) -> None:
        self.wake_calls += 1
        self.sleeping = False


def _backend(engine=None, gpu=16500, preload=None, shutdown=None, process_present=None, unload_mode="sleep"):
    calls = {"preload": 0, "shutdown": 0}

    def _preload():
        calls["preload"] += 1

    def _shutdown():
        calls["shutdown"] += 1

    return MinerU345Backend(
        engine_provider=lambda: engine,
        measure_gpu=lambda: gpu,
        preload=preload or _preload,
        shutdown=shutdown or _shutdown,
        process_present=process_present,
        unload_mode=unload_mode,
    ), calls


def test_load_wakes_sleeping_engine():
    engine = FakeEngine(sleeping=True)
    backend, calls = _backend(engine)
    load_ms = asyncio.run(backend.load_model(timeout=5))
    assert engine.wake_calls == 1
    assert engine.sleeping is False
    assert isinstance(load_ms, int)
    assert calls["preload"] == 0


def test_load_preloads_when_engine_absent():
    backend, calls = _backend(engine=None)
    load_ms = asyncio.run(backend.load_model(timeout=5))
    assert calls["preload"] == 1
    assert isinstance(load_ms, int)


def test_unload_uses_sleep_when_gpu_released():
    engine = FakeEngine()
    backend, calls = _backend(engine, gpu=512)
    gpu = asyncio.run(backend.unload_model(timeout=5))
    assert engine.sleep_calls == 1
    assert gpu == 512
    assert calls["shutdown"] == 0


def test_unload_falls_back_to_shutdown_when_sleep_residual_high():
    engine = FakeEngine()
    backend, calls = _backend(engine, gpu=4096, process_present=lambda: True)
    gpu = asyncio.run(backend.unload_model(timeout=1))
    assert engine.sleep_calls == 1
    assert calls["shutdown"] == 1
    assert gpu == 4096


def test_unload_falls_back_to_shutdown_when_sleep_raises():
    engine = FakeEngine()
    engine.sleep_raises = True
    backend, calls = _backend(engine, gpu=0)
    gpu = asyncio.run(backend.unload_model(timeout=1))
    assert calls["shutdown"] == 1
    assert gpu == 0


def test_unload_without_engine_reports_current_gpu():
    backend, calls = _backend(engine=None, gpu=0)
    gpu = asyncio.run(backend.unload_model(timeout=1))
    assert gpu == 0
    assert calls["shutdown"] == 0


def test_unload_skips_sleep_when_engine_already_sleeping():
    """vLLM 0.21 对已 sleeping 引擎重复 sleep 可能报空异常；已睡且残留低时直接返回。"""
    engine = FakeEngine(sleeping=True)
    backend, calls = _backend(engine, gpu=512)
    gpu = asyncio.run(backend.unload_model(timeout=5))
    assert engine.sleep_calls == 0
    assert gpu == 512
    assert calls["shutdown"] == 0


def test_unload_shuts_down_when_already_sleeping_but_residual_high():
    engine = FakeEngine(sleeping=True)
    backend, calls = _backend(engine, gpu=4096, process_present=lambda: True)
    gpu = asyncio.run(backend.unload_model(timeout=0.2))
    assert engine.sleep_calls == 0
    assert calls["shutdown"] == 1
    assert gpu == 4096


def test_unload_measure_failure_with_process_alive_fails_closed():
    """NVML 查询失败且 EngineCore 仍存在时，不能报告 released。"""
    engine = FakeEngine()
    backend, calls = _backend(engine, gpu=None, process_present=lambda: True)
    try:
        asyncio.run(backend.unload_model(timeout=0.2))
    except RuntimeError as exc:
        assert "gpu_measure_unavailable" in str(exc)
    else:
        raise AssertionError("unload must fail closed when GPU measurement is unavailable")
    assert calls["shutdown"] == 1


def test_unload_measure_failure_with_process_gone_returns_zero():
    """NVML 查询失败但 EngineCore 已退出，可确认显存随进程释放。"""
    engine = FakeEngine()
    backend, calls = _backend(engine, gpu=None, process_present=lambda: False)
    assert asyncio.run(backend.unload_model(timeout=0.2)) == 0
    assert calls["shutdown"] == 1
