"""清卡器顺序测试：优先 ImageHub unload，不行再 stop，最后 kill。"""
import asyncio

from multicard.cleaner import CardCleaner, CleanResult
from multicard.config import Settings


def _cleaner():
    return CardCleaner(Settings(cleanup_threshold_mb=1024, cleanup_wait_s=0.2, cleanup_force=True))


def test_force_reclaim_stops_systemd_unit_before_kill(monkeypatch):
    c = _cleaner()
    calls = []

    async def fake_run(cmd, timeout=10.0):
        calls.append(cmd)
        return ""

    monkeypatch.setattr(c, "_run", fake_run)
    monkeypatch.setattr(c, "_systemd_unit", lambda pid: "comfyui-h3.service")
    monkeypatch.setattr(c, "_proc_starttime", lambda pid: "123")
    asyncio.run(c._force_reclaim([
        {"pid": 999999999, "used_mb": 14548, "own": False, "starttime": "123"}
    ]))
    assert calls and calls[0][:3] == ["systemctl", "stop", "comfyui-h3.service"]


def test_force_reclaim_stops_container_before_kill(monkeypatch):
    c = _cleaner()
    calls = []

    async def fake_run(cmd, timeout=10.0):
        calls.append(cmd)
        return "/paddle-v6" if cmd[:2] == ["docker", "inspect"] else ""

    monkeypatch.setattr(c, "_run", fake_run)
    monkeypatch.setattr(c, "_systemd_unit", lambda pid: None)
    monkeypatch.setattr(c, "_container_id", lambda pid: "a" * 64)
    monkeypatch.setattr(c, "_proc_starttime", lambda pid: "123")
    asyncio.run(c._force_reclaim([
        {"pid": 999999999, "used_mb": 6000, "own": False, "starttime": "123"}
    ]))
    stops = [cmd for cmd in calls if cmd[:2] == ["docker", "stop"]]
    assert stops == [["docker", "stop", "-t", "10", "paddle-v6"]]


def test_protected_systemd_unit_is_never_killed(monkeypatch):
    c = _cleaner()
    calls = []

    async def fake_run(cmd, timeout=10.0):
        calls.append(cmd)
        return ""

    monkeypatch.setattr(c, "_run", fake_run)
    monkeypatch.setattr(c, "_systemd_unit", lambda pid: "docker.service")
    monkeypatch.setattr(c, "_proc_starttime", lambda pid: "123")
    killed = asyncio.run(c._force_reclaim([
        {"pid": 999999999, "used_mb": 14548, "own": False, "starttime": "123"}
    ]))
    assert calls == [] and killed == []


def test_own_pid_fails_closed_without_container_identity():
    c = _cleaner()
    assert c._is_own_pid(1, set()) is False


def test_clean_prefers_image_release_before_force(monkeypatch):
    c = _cleaner()
    order = []
    procs = {"other": [{"pid": 1, "used_mb": 14548, "own": False, "starttime": "1"}]}

    async def gpu_processes(gpu):
        return procs["other"]

    async def image_release(gpu=None):
        assert gpu == 0
        order.append("image_release")
        procs["other"] = []

    async def force_reclaim(got):
        order.append("force")
        return ["pid:1"]

    monkeypatch.setattr(c, "gpu_processes", gpu_processes)
    monkeypatch.setattr(c, "_image_release", image_release)
    monkeypatch.setattr(c, "_force_reclaim", force_reclaim)
    res = asyncio.run(c.clean(0))
    assert isinstance(res, CleanResult) and res.ok and res.action == "image_release"
    assert order == ["image_release"]


def test_image_release_payload_is_scoped_to_gpu_and_domain(monkeypatch):
    captured = {}

    class FakeResp:
        status_code = 200

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None, **kw):
            captured["url"] = url
            captured["json"] = json
            captured["headers"] = headers
            return FakeResp()

    monkeypatch.setattr("multicard.cleaner.httpx.AsyncClient", FakeClient)
    c = CardCleaner(Settings(
        cleanup_url="https://127.0.0.1:5569/api/internal/image/release",
        cleanup_wait_s=1.0,
    ))
    monkeypatch.setattr(c, "_load_cleanup_token", lambda: "node-token")
    asyncio.run(c._image_release(0))
    assert captured["json"] == {"gpus": [0], "domain": "OCR"}
    assert captured["headers"] == {"X-Node-Token": "node-token"}
    assert captured["url"].endswith("/api/internal/image/release")
