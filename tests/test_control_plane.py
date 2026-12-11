"""OCR 控制面单元测试（不依赖 GPU / MinerU）。

验证 Aster 契约：
- /control/health 字段与真实状态
- busy = active_requests > 0 或 waiting_requests > 0 → 409
- unload 幂等、同步 200 / 超时 202
- load 返回 load_ms
- 令牌鉴权
"""
import asyncio

import pytest
from fastapi.testclient import TestClient

from src.control.app import create_control_app
from src.control.service import ControlService

TOKEN = "test-control-token"
HEADERS = {"X-Control-Token": TOKEN}


class FakeBackend:
    """可注入的假后端，模拟 MinerU 引擎状态。"""

    def __init__(self):
        self.engine_present = True
        self.gpu_mem_mb = 16500
        self.load_calls = 0
        self.unload_calls = 0
        self.fail_load = False
        self.fail_unload = False
        self.load_ms = 1234

    def engine_loaded(self) -> bool:
        return self.engine_present

    def measure_gpu_mem_mb(self, auto_track: bool = False):
        return self.gpu_mem_mb

    async def load_model(self, timeout: float) -> int:
        self.load_calls += 1
        if self.fail_load:
            raise RuntimeError("load boom")
        self.engine_present = True
        self.gpu_mem_mb = 16500
        return self.load_ms

    async def unload_model(self, timeout: float) -> int:
        self.unload_calls += 1
        if self.fail_unload:
            raise RuntimeError("unload boom")
        self.engine_present = False
        self.gpu_mem_mb = 0
        return 0


class SlowBackend(FakeBackend):
    def __init__(self, delay: float = 0.2):
        super().__init__()
        self.delay = delay

    async def unload_model(self, timeout: float) -> int:
        self.unload_calls += 1
        await asyncio.sleep(self.delay)
        self.engine_present = False
        self.gpu_mem_mb = 0
        return 0


def _service(backend=None, waiting=0, active=0, auto_load=True):
    backend = backend or FakeBackend()
    svc = ControlService(
        backend=backend, waiting_provider=lambda: waiting, auto_load=auto_load
    )
    svc.state = "loaded"
    svc.gpu_mem_mb = backend.gpu_mem_mb
    svc.engine_present = backend.engine_loaded()
    svc.active_requests = active
    return svc


def _client(svc, token=TOKEN):
    return TestClient(create_control_app(svc, token=token))


# ── health ───────────────────────────────────────────────────────────

def test_health_contains_contract_fields():
    h = _service().health()
    assert h["ok"] is True
    assert h["model_loaded"] is True
    assert h["model"] == "mineru"
    assert h["state"] == "loaded"
    assert h["gpu_mem_mb"] == 16500
    assert h["active_requests"] == 0
    assert h["waiting_requests"] == 0


def test_health_reports_unloaded_when_state_and_gpu_are_empty():
    svc = _service()
    svc.state = "unloaded"
    svc.gpu_mem_mb = 0
    svc.engine_present = False
    h = svc.health()
    assert h["model_loaded"] is False
    assert h["state"] == "unloaded"


def test_health_includes_waiting_requests():
    h = _service(waiting=3).health()
    assert h["waiting_requests"] == 3


# ── unload ───────────────────────────────────────────────────────────

def test_unload_busy_when_active_requests():
    svc = _service(active=1)
    res = asyncio.run(svc.unload())
    assert res.status_code == 409
    assert res.body["ok"] is False
    assert res.body["error"] == "busy"
    assert svc.state == "loaded"


def test_unload_busy_when_waiting_requests():
    svc = _service(waiting=1)
    res = asyncio.run(svc.unload())
    assert res.status_code == 409
    assert res.body["error"] == "busy"


def test_unload_releases_engine_and_updates_state():
    backend = FakeBackend()
    svc = _service(backend)
    res = asyncio.run(svc.unload())
    assert res.status_code == 200
    assert res.body["ok"] is True
    assert res.body["released"] is True
    assert res.body["gpu_mem_mb"] == 0
    assert svc.state == "unloaded"
    assert svc.health()["model_loaded"] is False
    assert backend.unload_calls == 1


def test_unload_is_idempotent_when_already_unloaded():
    backend = FakeBackend()
    backend.engine_present = False
    backend.gpu_mem_mb = 0
    svc = _service(backend)
    svc.state = "unloaded"
    svc.gpu_mem_mb = 0
    svc.engine_present = False
    res = asyncio.run(svc.unload())
    assert res.status_code == 200
    assert res.body["already"] is True
    assert backend.unload_calls == 0


def test_unload_is_idempotent_after_sleep_engine_still_present():
    """sleep 卸载后引擎对象仍在，但状态已是 unloaded，再次 unload 应直接 already。"""
    backend = FakeBackend()
    backend.engine_present = True
    backend.gpu_mem_mb = 0
    svc = _service(backend)
    svc.state = "unloaded"
    svc.gpu_mem_mb = 0
    svc.engine_present = True
    res = asyncio.run(svc.unload())
    assert res.status_code == 200
    assert res.body["already"] is True
    assert backend.unload_calls == 0


def test_unload_returns_202_when_not_finished_in_time():
    backend = SlowBackend(delay=0.2)
    svc = _service(backend)

    async def run():
        res = await svc.unload(sync_timeout=0.05)
        assert res.status_code == 202
        assert res.body["state"] == "unloading"
        for _ in range(50):
            if svc.state == "unloaded":
                break
            await asyncio.sleep(0.02)
        assert svc.state == "unloaded"
        assert svc.gpu_mem_mb == 0

    asyncio.run(run())


def test_unload_failure_sets_error_state():
    backend = FakeBackend()
    backend.fail_unload = True
    svc = _service(backend)
    res = asyncio.run(svc.unload())
    assert res.status_code == 500
    assert res.body["ok"] is False
    assert svc.state == "error"


# ── load ─────────────────────────────────────────────────────────────

def test_load_returns_elapsed_ms_and_sets_state():
    backend = FakeBackend()
    backend.engine_present = False
    backend.gpu_mem_mb = 0
    svc = _service(backend)
    svc.state = "unloaded"
    svc.gpu_mem_mb = 0
    svc.engine_present = False
    res = asyncio.run(svc.load())
    assert res.status_code == 200
    assert res.body["ok"] is True
    assert res.body["loaded"] is True
    assert res.body["load_ms"] == backend.load_ms
    assert svc.state == "loaded"
    assert backend.load_calls == 1


def test_load_is_idempotent_when_loaded():
    backend = FakeBackend()
    svc = _service(backend)
    res = asyncio.run(svc.load())
    assert res.status_code == 200
    assert res.body["already"] is True
    assert backend.load_calls == 0


def test_load_failure_sets_error_state():
    backend = FakeBackend()
    backend.engine_present = False
    backend.gpu_mem_mb = 0
    backend.fail_load = True
    svc = _service(backend)
    svc.state = "unloaded"
    svc.gpu_mem_mb = 0
    svc.engine_present = False
    res = asyncio.run(svc.load())
    assert res.status_code == 500
    assert res.body["ok"] is False
    assert svc.state == "error"


# ── 业务请求计数 / 自动加载 ─────────────────────────────────────────

def test_before_parse_counts_active_and_releases():
    svc = _service()

    async def run():
        await svc.before_parse()
        assert svc.health()["active_requests"] == 1
        await svc.after_parse()

    asyncio.run(run())
    assert svc.health()["active_requests"] == 0


def test_before_parse_strict_mode_raises_control_not_ready():
    """严格让卡：未加载时业务请求必须收到明确的 ControlNotReady。"""
    from src.control.service import ControlNotReady

    svc = _service(auto_load=False)
    svc.state = "unloaded"
    svc.gpu_mem_mb = 0
    svc.engine_present = False

    async def run():
        return await svc.before_parse()

    with pytest.raises(ControlNotReady) as excinfo:
        asyncio.run(run())

    assert excinfo.value.code == "control_unloaded"
    assert svc.health()["active_requests"] == 0


def test_before_parse_auto_loads_when_unloaded():
    backend = FakeBackend()
    backend.engine_present = False
    backend.gpu_mem_mb = 0
    svc = _service(backend)
    svc.state = "unloaded"
    svc.gpu_mem_mb = 0
    svc.engine_present = False

    async def run():
        await svc.before_parse()
        await svc.after_parse()

    asyncio.run(run())
    assert backend.load_calls == 1
    assert svc.state == "loaded"


def test_before_parse_waits_for_running_unload_then_loads():
    backend = SlowBackend(delay=0.1)
    svc = _service(backend)

    async def run():
        res = await svc.unload(sync_timeout=0.02)
        assert res.status_code == 202
        await svc.before_parse()  # 等卸载结束后自动加载
        await svc.after_parse()

    asyncio.run(run())
    assert backend.load_calls == 1
    assert svc.state == "loaded"


def test_before_parse_rejects_when_auto_load_disabled():
    """严格让卡模式：未加载时业务请求不得绕过 /control/load 把模型拉起。"""
    backend = FakeBackend()
    backend.engine_present = False
    backend.gpu_mem_mb = 0
    svc = _service(backend, auto_load=False)
    svc.state = "unloaded"
    svc.gpu_mem_mb = 0
    svc.engine_present = False

    with pytest.raises(RuntimeError):
        asyncio.run(svc.before_parse())

    assert backend.load_calls == 0
    assert svc.health()["active_requests"] == 0


def test_control_load_still_works_when_auto_load_disabled():
    backend = FakeBackend()
    backend.engine_present = False
    backend.gpu_mem_mb = 0
    svc = _service(backend, auto_load=False)
    svc.state = "unloaded"
    svc.gpu_mem_mb = 0
    svc.engine_present = False

    res = asyncio.run(svc.load())
    assert res.status_code == 200
    assert res.body["loaded"] is True
    assert backend.load_calls == 1


# ── HTTP 层 ─────────────────────────────────────────────────────────

def test_control_endpoints_require_token():
    client = _client(_service())
    r = client.get("/control/health")
    assert r.status_code == 401
    assert r.json()["error"] == "unauthorized"

    r = client.get("/control/health", headers={"X-Control-Token": "wrong"})
    assert r.status_code == 401


def test_control_health_over_http():
    client = _client(_service())
    r = client.get("/control/health", headers=HEADERS)
    assert r.status_code == 200
    body = r.json()
    assert body["model_loaded"] is True
    assert body["state"] == "loaded"
    assert "waiting_requests" in body


def test_control_unload_busy_over_http():
    client = _client(_service(active=1))
    r = client.post("/control/unload", headers=HEADERS)
    assert r.status_code == 409
    assert r.json()["error"] == "busy"


def test_control_unload_and_load_over_http():
    backend = FakeBackend()
    svc = _service(backend)
    client = _client(svc)

    r = client.post("/control/unload", headers=HEADERS)
    assert r.status_code == 200
    assert r.json()["released"] is True

    r = client.post("/control/load", headers=HEADERS)
    assert r.status_code == 200
    assert r.json()["loaded"] is True
    assert "load_ms" in r.json()


def test_control_runner_error_returns_contract_error():
    async def bad_runner(coro):
        coro.close()
        raise RuntimeError("main loop down")

    app = create_control_app(_service(), token=TOKEN, runner=bad_runner)
    client = TestClient(app)
    r = client.post("/control/unload", headers=HEADERS)
    assert r.status_code == 500
    assert r.json()["ok"] is False
    assert r.json()["error"] == "control_error"


# ── TaskManager 排队计数 ────────────────────────────────────────────

def test_task_manager_counts_queued_tasks():
    from src.task.manager import TaskManager
    from src.task.models import TaskStatus

    tm = TaskManager()
    ids = [tm.create_task(f"{i}.pdf") for i in range(3)]
    tm.tasks[ids[0]].status = TaskStatus.QUEUED
    tm.tasks[ids[1]].status = TaskStatus.QUEUED
    tm.tasks[ids[2]].status = TaskStatus.PROCESSING
    assert tm.count_waiting() == 2
