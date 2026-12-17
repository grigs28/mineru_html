"""MinerU 4.x 控制后端适配测试（假引擎，不安装 MinerU 4）。"""
import asyncio
import sys
import types

import pytest

from src.control.mineru_backend import (
    MinerU345Backend,
    MinerU444Backend,
    create_mineru_backend,
)


class FakeEngine444:
    def __init__(self, sleeping=False):
        self.sleeping = sleeping
        self.sleep_calls = 0
        self.wake_calls = 0

    async def is_sleeping(self) -> bool:
        return self.sleeping

    async def sleep(self, level: int = 1) -> None:
        self.sleep_calls += 1
        self.sleeping = True

    async def wake_up(self, tags=None) -> None:
        self.wake_calls += 1
        self.sleeping = False


class SlowProbeEngine(FakeEngine444):
    async def is_sleeping(self) -> bool:
        await asyncio.sleep(10)
        return False


def _backend(engine=None, gpu=16500, preload=None, shutdown=None, process_present=None, unload_mode="sleep"):
    calls = {"preload": 0, "shutdown": 0}

    def _preload():
        calls["preload"] += 1

    def _shutdown():
        calls["shutdown"] += 1

    backend = MinerU444Backend(
        engine_provider=lambda: engine,
        measure_gpu=lambda auto_track=False: gpu,
        preload=preload or _preload,
        shutdown=shutdown or _shutdown,
        process_present=process_present or (lambda: False),
        unload_mode=unload_mode,
    )
    return backend, calls


def test_load_wakes_sleeping_engine_444():
    engine = FakeEngine444(sleeping=True)
    backend, calls = _backend(engine)
    load_ms = asyncio.run(backend.load_model(timeout=5))
    assert engine.wake_calls == 1
    assert engine.sleeping is False
    assert isinstance(load_ms, int)
    assert calls["preload"] == 0


def test_load_preloads_when_engine_absent_444():
    backend, calls = _backend(engine=None)
    load_ms = asyncio.run(backend.load_model(timeout=5))
    assert calls["preload"] == 1
    assert isinstance(load_ms, int)


def test_unload_skips_sleep_when_already_sleeping_444():
    engine = FakeEngine444(sleeping=True)
    backend, calls = _backend(engine, gpu=512)
    gpu = asyncio.run(backend.unload_model(timeout=5))
    assert engine.sleep_calls == 0
    assert gpu == 512
    assert calls["shutdown"] == 0


def test_unload_uses_sleep_444():
    engine = FakeEngine444()
    backend, calls = _backend(engine, gpu=512)
    gpu = asyncio.run(backend.unload_model(timeout=5))
    assert engine.sleep_calls == 1
    assert gpu == 512
    assert calls["shutdown"] == 0


def test_unload_falls_back_to_shutdown_444():
    engine = FakeEngine444()
    backend, calls = _backend(engine, gpu=4096, process_present=lambda: True)
    gpu = asyncio.run(backend.unload_model(timeout=0.2))
    assert engine.sleep_calls == 1
    assert calls["shutdown"] == 1
    assert gpu == 4096


def test_unload_probe_timeout_falls_back_to_shutdown_444():
    engine = SlowProbeEngine()
    backend, calls = _backend(engine, gpu=512, process_present=lambda: True)
    gpu = asyncio.run(backend.unload_model(timeout=0.2))
    assert engine.sleep_calls == 0
    assert calls["shutdown"] == 1
    assert gpu == 512


def test_unload_without_engine_high_residual_shuts_down_444():
    backend, calls = _backend(engine=None, gpu=4096, process_present=lambda: True)
    gpu = asyncio.run(backend.unload_model(timeout=0.2))
    assert calls["shutdown"] == 1
    assert gpu == 4096


def test_unload_without_engine_measure_failure_process_alive_fails_closed_444():
    backend, calls = _backend(engine=None, gpu=None, process_present=lambda: True)
    with pytest.raises(RuntimeError):
        asyncio.run(backend.unload_model(timeout=0.2))
    assert calls["shutdown"] == 1


def test_unload_without_engine_measure_failure_process_gone_returns_zero_444():
    backend, calls = _backend(engine=None, gpu=None, process_present=lambda: False)
    gpu = asyncio.run(backend.unload_model(timeout=0.2))
    assert calls["shutdown"] == 1
    assert gpu == 0


def test_unload_keeps_numeric_residual_fail_closed_444():
    """有数值残留时以数值为准（fail closed），由 service 报错。

    避免误判靠加载时的差集指纹（见 test_track_new_engine_pid_*），
    而不是在等待阶段用进程名扫描覆盖显存数字。
    """
    backend, calls = _backend(engine=None, gpu=6058, process_present=lambda: False)
    gpu = asyncio.run(backend.unload_model(timeout=0.2))
    assert calls["shutdown"] == 1
    assert gpu == 6058


def test_load_probe_timeout_raises_444():
    engine = SlowProbeEngine()
    backend, calls = _backend(engine)
    with pytest.raises(RuntimeError):
        asyncio.run(backend.load_model(timeout=0.2))
    assert calls["preload"] == 0


def test_factory_returns_345_without_mineru(monkeypatch):
    monkeypatch.setitem(sys.modules, "mineru", None)
    monkeypatch.setitem(sys.modules, "mineru.version", None)
    assert isinstance(create_mineru_backend(), MinerU345Backend)


def test_factory_returns_444_for_mineru_4(monkeypatch):
    fake_mineru = types.ModuleType("mineru")
    fake_version = types.ModuleType("mineru.version")
    fake_version.__version__ = "4.4.4"
    fake_mineru.version = fake_version
    monkeypatch.setitem(sys.modules, "mineru", fake_mineru)
    monkeypatch.setitem(sys.modules, "mineru.version", fake_version)
    assert isinstance(create_mineru_backend(), MinerU444Backend)


def _install_runtime_module(monkeypatch, singleton_cls):
    """注入假的 mineru.model.vlm.runtime，供 4.x 引擎探测函数导入。"""
    for name in ("mineru", "mineru.model", "mineru.model.vlm"):
        module = types.ModuleType(name)
        monkeypatch.setitem(sys.modules, name, module)
    runtime = types.ModuleType("mineru.model.vlm.runtime")
    runtime.ModelSingleton = singleton_cls
    monkeypatch.setitem(sys.modules, "mineru.model.vlm.runtime", runtime)


def test_get_async_llm_444_reads_native_async_predictor(monkeypatch):
    """原生异步路径：AsyncVlmPredictor._runtime_handle._predictor.client.vllm_async_llm。"""
    from src.control import mineru_backend as mb

    engine = object()

    class VlmClient:
        vllm_async_llm = engine

    class MinerUClient:
        client = VlmClient()

    class RuntimeHandle:
        _predictor = MinerUClient()

    class AsyncVlmPredictor:
        _runtime_handle = RuntimeHandle()

    models = {(1,): AsyncVlmPredictor()}

    class FakeSingleton:
        def __init__(self):
            self._models = models

    _install_runtime_module(monkeypatch, FakeSingleton)

    assert mb._get_async_llm_444() is engine


def test_preload_444_cache_key_matches_parse_path(monkeypatch):
    """预加载与解析必须传相同 kwargs，否则会建出第二个引擎。"""
    from src.control import mineru_backend as mb

    calls = []

    class FakeSingleton:
        def __init__(self):
            self._models = {}

        def get_model(self, backend, model_path, server_url, **kwargs):
            calls.append({"backend": backend, **kwargs})
            return object()

    _install_runtime_module(monkeypatch, FakeSingleton)

    config = types.ModuleType("mineru.config")
    settings = types.SimpleNamespace(
        server_url=None, engine="vllm", max_concurrency=128
    )
    config.get_config = lambda: types.SimpleNamespace(
        model=types.SimpleNamespace(vlm=settings)
    )
    monkeypatch.setitem(sys.modules, "mineru.config", config)

    selector = types.ModuleType("mineru.model.vlm.selector")
    selector.get_vlm_engine = lambda engine, is_async=True: "vllm-async-engine"
    monkeypatch.setitem(sys.modules, "mineru.model.vlm.selector", selector)

    mb._default_preload_444()

    # 模拟上游 client.get_vlm_predictor 的解析路径调用
    FakeSingleton().get_model(
        "vllm-async-engine", None, None, max_concurrency=settings.max_concurrency
    )

    assert len(calls) == 2
    assert calls[0] == calls[1]
    assert calls[0]["enable_sleep_mode"] is True
    assert calls[0]["max_concurrency"] == 128


def test_unload_shutdown_mode_full_release_444(monkeypatch):
    import os
    from src.control.mineru_backend import _resolve_unload_mode
    engine = FakeEngine444()
    backend, calls = _backend(engine, gpu=0, unload_mode="shutdown")
    gpu = asyncio.run(backend.unload_model(timeout=5))
    assert calls["shutdown"] == 1
    assert engine.sleep_calls == 0
    assert gpu == 0

    # 默认（未显式配置）为 shutdown；显式 sleep 仍可走旧路径
    monkeypatch.delenv("MINERU_CONTROL_UNLOAD_MODE", raising=False)
    assert _resolve_unload_mode() == "shutdown"
    monkeypatch.setenv("MINERU_CONTROL_UNLOAD_MODE", "sleep")
    assert _resolve_unload_mode() == "sleep"
