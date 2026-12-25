"""70 MinerU 多卡控制器单元测试。"""
import asyncio

import pytest

from multicard.app import extract_task_id, parse_task_ids, task_id_from_output_path
from multicard.center_config import parse_center_config
from multicard.config import CardSpec, Settings
from multicard.lease import Lease, LeaseLost, LeaseTimeout
from multicard.service import MultiCardService


def _spec(gpu: int) -> CardSpec:
    return CardSpec(
        gpu=gpu,
        api_url=f"http://127.0.0.1:{27860 + gpu * 2}",
        control_url=f"http://127.0.0.1:{27861 + gpu * 2}",
        control_token=f"tok-{gpu}",
    )


def _settings(**kw) -> Settings:
    defaults = dict(
        work_wait_s=2.0,
        idle_grace_s=10.0,
        auto_unload=True,
        lease_ttl_s=900,
        lease_renew_ratio=0.4,
        per_card_capacity=1,
        load_timeout_s=5.0,
        unload_timeout_s=5.0,
        retry_backoff_s=0.05,
        task_poll_s=0.05,
    )
    defaults.update(kw)
    return Settings(**defaults)


class FakeConfig:
    def __init__(self, allowed=(0, 1), server_id="srv-70", error=None):
        self.last = type("Cfg", (), {
            "server_id": server_id, "epoch": "e1", "revision": 21,
            "allowed_gpus": tuple(allowed), "last_error": error, "updated_at": None,
        })()
        self.fetched = 0

    async def fetch(self):
        self.fetched += 1
        return self.last

    async def aclose(self):
        pass


class FakeLeaseClient:
    def __init__(self, busy=(), order=None):
        self.busy = set(busy)
        self.acquired: list[int] = []
        self.renewed: list[int] = []
        self.released: list[int] = []
        self.order = order if order is not None else []
        self.fail_release = False
        self.renew_lost = False
        self.adopt_error = None
        self.adopt_calls: list[dict] = []
        self.adopted_lease = None
        self.heartbeats: list[dict] = []

    async def adopt(self, payload: dict) -> dict:
        self.adopt_calls.append(payload)
        if self.adopt_error is not None:
            raise self.adopt_error
        return {
            "ok": True,
            "lease_id": "L-adopt",
            "epoch": 7,
            "server_id": "srv-70",
            "domain": payload["domain"],
            "model": payload["model"],
            "group_id": payload["group_id"],
            "gpus": payload["gpus"],
            "workers": payload["workers"],
            "mem_budget_mb": payload["mem_budget_mb"],
            "expires_at": 0.0,
        }

    async def heartbeat(self, domain: str, models: list[dict]) -> dict:
        self.heartbeats.append({"domain": domain, "models": models})
        return {"ok": True, "yield_leases": []}

    async def register_objects(self, placement_id: str, objects: list[dict]) -> list[dict]:
        self.registered = getattr(self, "registered", [])
        self.registered.append({"placement_id": placement_id, "objects": objects})
        return [
            {"kind": obj["kind"], "local_id": obj["local_id"],
             "object_id": "obj_" + obj["local_id"], "url": f"/ocr/mineru/api/task/obj_{obj['local_id']}"}
            for obj in objects
        ]

    async def report_objects(self, objects: list[dict]) -> bool:
        self.reported = getattr(self, "reported", [])
        self.reported.append(objects)
        return True

    async def acquire(self, gpu: int, ttl_s: int, wait_s: float) -> Lease:
        if gpu in self.busy:
            raise LeaseTimeout("busy")
        self.acquired.append(gpu)
        self.order.append(f"lease:{gpu}")
        return Lease(gpu=gpu, lease_id=f"L{gpu}", epoch=1, expires_at=10**12, ttl_s=ttl_s, group_id=f"mineru-gpu-{gpu}")

    async def renew(self, lease: Lease, ttl_s: int) -> float:
        if self.renew_lost:
            raise LeaseLost("gone")
        self.renewed.append(lease.gpu)
        return lease.expires_at

    async def release(self, lease: Lease) -> bool:
        if self.fail_release:
            return False
        self.released.append(lease.gpu)
        self.order.append(f"release:{lease.gpu}")
        return True

    async def aclose(self):
        pass


class FakeControl:
    def __init__(self, load_delay=0.0, order=None, fail_load=()):
        self.load_delay = load_delay
        self.loads: list[int] = []
        self.unloads: list[int] = []
        self.order = order if order is not None else []
        self.fail_load = set(fail_load)
        self.loaded: set[int] = set()

    async def load(self, spec: CardSpec):
        self.loads.append(spec.gpu)
        delay = self.load_delay.get(spec.gpu, 0.0) if isinstance(self.load_delay, dict) else self.load_delay
        await asyncio.sleep(delay)
        if spec.gpu in self.fail_load:
            raise RuntimeError("load_failed")
        self.loaded.add(spec.gpu)
        self.order.append(f"load:{spec.gpu}")
        return {"ok": True, "loaded": True}

    async def unload(self, spec: CardSpec):
        self.unloads.append(spec.gpu)
        self.loaded.discard(spec.gpu)
        self.order.append(f"unload:{spec.gpu}")
        return {"ok": True, "released": True}

    async def health(self, spec: CardSpec):
        loaded = spec.gpu in self.loaded
        return {"ok": True, "model_loaded": loaded, "state": "loaded" if loaded else "unloaded"}

    async def aclose(self):
        pass


def _make_service(**kw):
    order = []
    lease = FakeLeaseClient(busy=kw.pop("busy", ()), order=order)
    control = FakeControl(order=order)
    cleaner = kw.pop("cleaner", None)
    clock = {"t": 1000.0}
    service = MultiCardService(
        {0: _spec(0), 1: _spec(1)},
        _settings(**kw),
        FakeConfig(),
        lease,
        control,
        cleaner=cleaner,
        clock=lambda: clock["t"],
    )
    return service, lease, control, clock


def test_parse_center_config_models_and_domain_gpu():
    payload = {
        "server_id": "srv-70", "epoch": "9aa3b93e970c", "revision": 21,
        "domains": {"OCR": {"enabled": True, "models": {"mineru": {"enabled": True, "gpus": [0, 1, 9]}}}},
    }
    cfg = parse_center_config(payload, {0, 1})
    assert cfg.last_error is None
    assert cfg.server_id == "srv-70"
    assert cfg.allowed_gpus == (0, 1)  # 9 不在本机配置中被忽略

    payload2 = {
        "server_id": "srv-70", "epoch": 0, "revision": 3,
        "domains": {"OCR": {"enabled": True, "gpus": [1, 0]}},
    }
    assert parse_center_config(payload2, {0, 1}).allowed_gpus == (0, 1)

    disabled = {
        "server_id": "srv-70", "epoch": "e", "revision": 4,
        "domains": {"OCR": {"models": {"mineru": {"enabled": False, "gpus": [0]}}}},
    }
    assert parse_center_config(disabled, {0, 1}).allowed_gpus == ()


def test_parse_center_config_rejects_bad_gpu():
    payload = {
        "server_id": "srv-70", "epoch": "e", "revision": 1,
        "domains": {"OCR": {"models": {"mineru": {"gpus": [True, -1]}}}},
    }
    cfg = parse_center_config(payload, {0, 1})
    assert cfg.last_error and "非法 GPU" in cfg.last_error


def test_task_id_helpers():
    assert extract_task_id("/api/task/abc-1", "") == "abc-1"
    assert extract_task_id("/api/task/abc-1/markdown", "") == "abc-1"
    assert extract_task_id("/api/tasks", "") is None
    assert extract_task_id("/api/download_zip", "task_id=xyz") == "xyz"
    assert task_id_from_output_path("/output/raw/abc_1_file/vlm/images/a.jpg", {"abc-1": 0}) == "abc-1"
    assert parse_task_ids({"task_ids": ["a", "b"]}) == ["a", "b"]
    assert parse_task_ids({"task_id": "c"}) == ["c"]
    assert parse_task_ids({}) == []


def test_two_concurrent_requests_use_both_gpus():
    async def run():
        service, lease, control, _ = _make_service()
        control.load_delay = 0.05
        cards = await asyncio.gather(service.acquire_for_work(), service.acquire_for_work())
        assert sorted(c.spec.gpu for c in cards) == [0, 1]
        assert sorted(lease.acquired) == [0, 1]
        assert sorted(control.loads) == [0, 1]
        for card in cards:
            assert card.model_state == "ready"
            assert card.busy >= 1
    asyncio.run(run())


def test_second_gpu_not_loaded_when_lease_busy():
    async def run():
        service, lease, control, _ = _make_service(busy={1})
        control.load_delay = 0.05
        cards = await asyncio.gather(service.acquire_for_work(), service.acquire_for_work())
        assert [c.spec.gpu for c in cards] == [0, 0]
        assert lease.acquired == [0]
        assert control.loads == [0]
        assert service.cards[0].busy == 2
        assert service.cards[1].model_state == "idle"
        assert "lease" in (service.cards[1].last_error or "")
    asyncio.run(run())


def test_idle_unload_then_release_single_card():
    async def run():
        service, lease, control, clock = _make_service(idle_grace_s=10)
        service.config.allowed_gpus = (0, 1)
        card = await service.acquire_for_work()
        assert card.spec.gpu == 0
        await service.register_tasks(card.spec.gpu, ["t1"])
        await service.release_inflight(card.spec.gpu)
        assert card.busy == 1

        # 任务未完成时不能卸载/退租
        clock["t"] += 20
        await service.tick_once()
        assert control.unloads == []
        assert lease.released == []

        # 任务完成，宽限期后 unload 再 release
        card.tasks["t1"] = "completed"
        card.last_active = clock["t"]
        clock["t"] += 11
        await service.tick_once()
        assert control.unloads == [0]
        assert lease.released == [0]
        assert card.model_state == "idle"
        assert card.lease is None
        order = [x for x in lease.order if x.endswith(":0")]
        assert order == ["lease:0", "load:0", "unload:0", "release:0"]
    asyncio.run(run())


def test_load_failure_releases_lease_and_retries():
    async def run():
        service, lease, control, _ = _make_service(work_wait_s=0.5)
        service.config.allowed_gpus = (0,)
        control.fail_load = {0}
        with pytest.raises(Exception):
            await service.acquire_for_work()
        assert lease.acquired == [0]
        assert lease.released == [0]
        assert service.cards[0].model_state == "idle"
        assert "load" in (service.cards[0].last_error or "")
    asyncio.run(run())


def test_renew_and_lease_lost_unloads():
    async def run():
        service, lease, control, clock = _make_service()
        card = await service.acquire_for_work()
        await service.release_inflight(card.spec.gpu)
        lease_obj = card.lease
        lease_obj.expires_at = clock["t"] + 1
        await service.tick_once()
        assert lease.renewed == [card.spec.gpu]

        lease.renew_lost = True
        lease_obj.expires_at = clock["t"]
        await service.tick_once()
        assert card.lease is None
        assert card.model_state == "idle"
        assert card.last_error == "lease_lost"
        assert control.unloads == [card.spec.gpu]
    asyncio.run(run())


def test_lease_client_protocol_and_mismatch():
    import httpx
    from multicard.lease import LeaseClient, LeaseError

    seen = []

    def handler(request: httpx.Request):
        import json
        body = json.loads(request.content or b"{}")
        seen.append((str(request.url), request.headers.get("x-agent-token"), body))
        if request.url.path.endswith("/lease/acquire"):
            if body.get("gpus") == [1]:
                return httpx.Response(504, json={"detail": "wait"})
            return httpx.Response(200, json={
                "ok": True, "lease_id": "L0", "epoch": 3, "gpus": [0],
                "expires_at": 1234.0,
            })
        if request.url.path.endswith("/lease/renew"):
            return httpx.Response(200, json={"ok": True, "expires_at": 2345.0})
        if request.url.path.endswith("/lease/release"):
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    async def run():
        client = LeaseClient("https://192.168.0.50:8443", "secret", None, transport=httpx.MockTransport(handler))
        try:
            lease = await client.acquire(0, ttl_s=900, wait_s=0)
            assert lease.lease_id == "L0" and lease.epoch == 3 and lease.gpu == 0
            assert seen[0][1] == "secret"
            assert seen[0][2]["domain"] == "OCR"
            assert seen[0][2]["gpus"] == [0]
            assert seen[0][2]["group_id"] == "mineru-gpu-0"
            assert await client.renew(lease, 900) == 2345.0
            assert await client.release(lease) is True
            release_body = seen[-1][2]
            assert release_body == {"domain": "OCR", "lease_id": "L0", "epoch": 3}
            with pytest.raises(LeaseTimeout):
                await client.acquire(1, ttl_s=900, wait_s=0)
        finally:
            await client.aclose()

    asyncio.run(run())


def test_center_config_client_keeps_last_good_on_error():
    import httpx
    from multicard.center_config import CenterConfigClient

    mode = {"value": "ok"}

    def handler(request: httpx.Request):
        if mode["value"] == "ok":
            return httpx.Response(200, json={
                "server_id": "srv-70", "epoch": "e1", "revision": 21,
                "domains": {"OCR": {"models": {"mineru": {"enabled": True, "gpus": [0, 1]}}}},
            })
        if mode["value"] == "401":
            return httpx.Response(401, json={"detail": "sec-secret-token"})
        return httpx.Response(200, json={
            "server_id": "srv-70", "epoch": "e1", "revision": 22,
            "domains": {"OCR": {"models": {"mineru": {"gpus": ["bad"]}}}},
        })

    async def run():
        client = CenterConfigClient(
            "https://192.168.0.50:8443", "sec-secret-token", None, {0, 1}, (0,),
            transport=httpx.MockTransport(handler),
        )
        try:
            cfg = await client.fetch()
            assert cfg.allowed_gpus == (0, 1) and cfg.last_error is None
            mode["value"] = "401"
            cfg = await client.fetch()
            assert cfg.allowed_gpus == (0, 1) and "HTTP 401" in cfg.last_error
            assert "sec-secret-token" not in cfg.last_error
            mode["value"] = "bad"
            cfg = await client.fetch()
            assert cfg.allowed_gpus == (0, 1) and "非法 GPU" in cfg.last_error
        finally:
            await client.aclose()

    asyncio.run(run())


def test_proxy_routes_work_and_task_affinity():
    import httpx
    from multicard.app import create_app

    class ProxyConfig(FakeConfig):
        pass

    async def run():
        order = []
        lease = FakeLeaseClient(order=order)
        control = FakeControl(order=order)
        settings = _settings(status_token="ctrl-secret")
        cfg = FakeConfig()
        cfg.last.revision = 21
        service = MultiCardService(
            {0: _spec(0), 1: _spec(1)}, settings, cfg, lease, control, clock=lambda: 1000.0
        )
        seen = []

        def handler(request: httpx.Request):
            seen.append((request.url.host, request.url.port, request.url.path))
            path = request.url.path
            if path == "/api/upload_with_progress":
                return httpx.Response(200, json={"task_ids": ["t1"]})
            if path == "/api/task/t1":
                return httpx.Response(200, json={"task_id": "t1", "status": "completed"})
            if path == "/api/tasks":
                port = request.url.port
                if port == 27860:
                    return httpx.Response(200, json=[{"task_id": "t1", "status": "completed"}])
                return httpx.Response(200, json=[{"task_id": "t2", "status": "processing"}])
            if path == "/api/version":
                return httpx.Response(200, json={"version": "v1.2.31"})
            return httpx.Response(404, json={"error": "not found"})

        proxy_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        app = create_app(service, settings, proxy_client=proxy_client)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://ctrl") as client:
            try:
                r = await client.post("/api/upload_with_progress", content=b"x" * 10,
                                      headers={"content-type": "multipart/form-data; boundary=x"})
                assert r.status_code == 200 and r.json()["task_ids"] == ["t1"]
                assert service.task_map["t1"] == 0
                assert service.cards[0].tasks["t1"] == "pending"

                r = await client.get("/api/task/t1")
                assert r.status_code == 200
                assert seen[-1][1] == 27860  # 回创建任务的卡

                r = await client.get("/api/tasks")
                assert r.status_code == 200
                assert sorted(t["task_id"] for t in r.json()) == ["t1", "t2"]
                assert service.task_map["t2"] == 1

                r = await client.get("/api/version")
                assert r.status_code == 200 and r.json()["version"] == "v1.2.31"

                r = await client.get("/health")
                assert r.status_code == 200 and r.json()["ok"] is True
                r = await client.get("/status")
                assert r.status_code == 401
                r = await client.get("/status", headers={"X-Controller-Token": "ctrl-secret"})
                assert r.status_code == 200 and r.json()["allowed_gpus"] == [0, 1]
                r = await client.post("/control/unload")
                assert r.status_code == 401
                # 单卡控制令牌不能触发跨卡控制操作
                r = await client.post("/control/unload", headers={"X-Control-Token": "tok-0"})
                assert r.status_code == 401
                r = await client.get("/control/health", headers={"X-Control-Token": "tok-0"})
                assert r.status_code == 401
                r = await client.get("/control/health", headers={"X-Control-Token": "ctrl-secret"})
                assert r.status_code == 200 and r.json()["ok"] is True
                assert r.json()["scoped_unload"] is True
                r = await client.post("/control/unload", headers={"X-Control-Token": "ctrl-secret"})
                assert r.status_code in (200, 409)
            finally:
                await proxy_client.aclose()

    asyncio.run(run())


def test_parse_center_config_disabled_domain_returns_empty():
    payload = {
        "server_id": "srv-70", "epoch": "e", "revision": 5,
        "domains": {"OCR": {"enabled": False}},
    }
    cfg = parse_center_config(payload, {0, 1})
    assert cfg.last_error is None
    assert cfg.allowed_gpus == ()


def test_release_lease_lost_counts_as_released():
    async def run():
        service, lease, control, _ = _make_service()
        card = await service.acquire_for_work()
        from multicard.lease import LeaseLost
        async def lost_release(_lease):
            raise LeaseLost("gone")
        lease.release = lost_release
        assert await service._release_lease_safe(card, card.lease) is True
    asyncio.run(run())


def test_disallowed_card_drains_and_releases_after_config_shrink():
    async def run():
        service, lease, control, clock = _make_service(idle_grace_s=100)
        card = await service.acquire_for_work()
        await service.release_inflight(card.spec.gpu)
        service.config.allowed_gpus = ()
        clock["t"] += 1
        await service.tick_once()
        assert control.unloads == [card.spec.gpu]
        assert lease.released == [card.spec.gpu]
        assert card.model_state == "idle" and card.lease is None
    asyncio.run(run())


def test_lease_lost_unload_failure_blocks_until_cleaned():
    async def run():
        service, lease, control, clock = _make_service()
        card = await service.acquire_for_work()
        await service.release_inflight(card.spec.gpu)
        # 模拟 unload 失败
        original_unload = control.unload
        async def failing_unload(spec):
            raise RuntimeError("unload_failed")
        control.unload = failing_unload
        await service.handle_lease_lost(card, card.lease)
        assert card.model_state == "error"
        assert card.lease is None
        assert "lease_lost" in (card.last_error or "")
        # unload 恢复后 tick 清理并回到 idle
        control.unload = original_unload
        clock["t"] += 5
        await service.tick_once()
        assert card.model_state == "idle"
        assert card.last_error is None
    asyncio.run(run())


def test_poll_tasks_removes_vanished_tasks():
    class Resp:
        def json(self):
            return []

    async def run():
        service, lease, control, clock = _make_service()
        card = await service.acquire_for_work()
        await service.register_tasks(card.spec.gpu, ["gone-task"])
        await service.release_inflight(card.spec.gpu)
        assert card.busy == 1
        async def empty_get(_url):
            return Resp()
        service.control_client_http_get = empty_get
        # 未超过缓冲时间前不清
        await service.poll_tasks_once()
        assert card.busy == 1
        clock["t"] += 10
        await service.poll_tasks_once()
        assert card.busy == 0
        assert "gone-task" not in card.tasks
        assert "gone-task" not in service.task_map
    asyncio.run(run())


def test_load_failure_unloads_and_keeps_error_when_unload_fails():
    async def run():
        service, lease, control, _ = _make_service(work_wait_s=0.5)
        service.config.allowed_gpus = (0,)
        control.fail_load = {0}
        async def failing_unload(spec):
            raise RuntimeError("unload_failed")
        async def error_health(spec):
            return {"ok": True, "state": "error", "model_loaded": True}
        control.unload = failing_unload
        control.health = error_health
        with pytest.raises(Exception):
            await service.acquire_for_work()
        card = service.cards[0]
        # 卸载未确认时保留租约并进入 error，避免释放后被别的域抢占
        assert card.model_state == "error"
        assert card.lease is not None
        assert lease.released == []
    asyncio.run(run())


def test_concurrent_requests_keep_their_own_loading_card():
    """请求 A 触发 GPU0、请求 B 触发 GPU1；A 的卡先就绪时不能被 B 抢走。"""
    async def run():
        service, lease, control, _ = _make_service()
        control.load_delay = {0: 0.01, 1: 0.25}
        cards = await asyncio.gather(service.acquire_for_work(), service.acquire_for_work())
        assert sorted(c.spec.gpu for c in cards) == [0, 1]
        assert sorted(lease.acquired) == [0, 1]
        assert sorted(control.loads) == [0, 1]
    asyncio.run(run())


def test_health_matches_ocr_gateway_heartbeat_contract():
    async def run():
        service, lease, control, _ = _make_service()
        await service.acquire_for_work()
        h = service.health()
        assert h["ok"] is True
        assert h["domain"] == "OCR"
        assert isinstance(h["serving"], int) and not isinstance(h["serving"], bool) and h["serving"] >= 0
        assert isinstance(h["waiting"], int) and h["waiting"] >= 0
        assert isinstance(h["oldest_wait_s"], (int, float))
    asyncio.run(run())


def test_auto_unload_disabled_keeps_model_until_unload_request():
    async def run():
        service, lease, control, clock = _make_service(auto_unload=False, auto_release_lease=False)
        card = await service.acquire_for_work()
        await service.register_tasks(card.spec.gpu, ["t1"])
        await service.release_inflight(card.spec.gpu)
        card.tasks["t1"] = "completed"
        clock["t"] += 100
        await service.tick_once()
        assert card.model_state == "ready"
        assert card.lease is not None and lease.released == []
        assert control.unloads == []

        status, body = await service.unload_all()
        assert status == 200 and body["ok"] is True
        assert control.unloads == [card.spec.gpu]
        assert lease.released == [card.spec.gpu]
        assert card.model_state == "idle" and card.lease is None
    asyncio.run(run())


def test_unload_all_rejects_busy_card():
    async def run():
        service, lease, control, _ = _make_service(auto_unload=False)
        card = await service.acquire_for_work()
        await service.register_tasks(card.spec.gpu, ["t1"])
        status, body = await service.unload_all()
        assert status == 409 and body["error"] == "busy"
        assert control.unloads == [] and lease.released == []
        assert card.model_state == "ready"
    asyncio.run(run())


def test_unload_all_rejects_loading_or_reserved_card():
    async def run():
        service, lease, control, _ = _make_service(auto_unload=False)
        control.load_delay = 0.2
        task = asyncio.create_task(service.acquire_for_work())
        await asyncio.sleep(0.05)
        card = service.cards[0]
        assert card.model_state == "loading" and card.reserved_by is not None
        status, body = await service.unload_all()
        assert status == 409 and body["error"] == "busy"
        assert card.activation_task is not None and not card.activation_task.done()
        got = await task
        assert got.spec.gpu == 0 and got.model_state == "ready"
        await service.release_inflight(0)
        status2, body2 = await service.unload_all()
        assert status2 == 200 and body2["ok"] is True
        assert card.model_state == "idle" and card.lease is None
    asyncio.run(run())


class FakeCleaner:
    def __init__(self, ok=True, error=None):
        self.ok = ok
        self.error = error
        self.calls: list[int] = []

    async def gpu_processes(self, gpu: int):
        # 仅返回本卡自有占用：热复用不应触发 clean
        return [{"pid": 1, "used_mb": 12000, "own": True, "starttime": "1"}]

    async def clean(self, gpu: int):
        self.calls.append(gpu)
        return type("CleanResult", (), {"ok": self.ok, "error": self.error})()


def test_idle_releases_lease_but_keeps_model_loaded():
    async def run():
        service, lease, control, clock = _make_service(
            auto_unload=False, auto_release_lease=True, lease_release_grace_s=0
        )
        card = await service.acquire_for_work()
        await service.register_tasks(card.spec.gpu, ["t1"])
        await service.release_inflight(card.spec.gpu)
        card.tasks["t1"] = "completed"
        clock["t"] += 1
        await service.tick_once()
        assert card.model_state == "loaded_hot"
        assert card.lease is None
        assert lease.released == [card.spec.gpu]
        assert control.unloads == []

        # 新任务：重新拿租约，复用已加载模型
        again = await service.acquire_for_work()
        assert again.spec.gpu == card.spec.gpu
        assert again.model_state == "ready" and again.lease is not None
        assert lease.acquired == [card.spec.gpu, card.spec.gpu]
        assert control.unloads == []
        await service.release_inflight(again.spec.gpu)
        await service.unload_all()
        assert control.unloads == [card.spec.gpu]
        assert card.model_state == "idle" and card.lease is None
    asyncio.run(run())


def test_cleaner_failure_aborts_load_and_releases_lease():
    async def run():
        cleaner = FakeCleaner(ok=False, error="image_busy")
        service, lease, control, _ = _make_service(
            work_wait_s=0.5, cleaner=cleaner, auto_release_lease=False
        )
        service.config.allowed_gpus = (0,)
        with pytest.raises(Exception):
            await service.acquire_for_work()
        assert cleaner.calls == [0]
        assert lease.acquired == [0]
        assert lease.released == [0]
        assert control.loads == []
        assert service.cards[0].model_state == "idle"
        assert "cleanup" in (service.cards[0].last_error or "")
    asyncio.run(run())


def test_cleaner_runs_before_load_and_reuse():
    async def run():
        cleaner = FakeCleaner(ok=True)
        service, lease, control, clock = _make_service(
            cleaner=cleaner, auto_unload=False, auto_release_lease=True, lease_release_grace_s=0
        )
        card = await service.acquire_for_work()
        assert cleaner.calls == [0]
        assert control.loads == [0]
        await service.release_inflight(card.spec.gpu)
        clock["t"] += 1
        await service.tick_once()
        assert card.model_state == "loaded_hot"
        # §21 热复用：容器/模型健康时跳过 cleaner 与 load，直接复用
        await service.acquire_for_work()
        assert cleaner.calls == [0]
        assert control.loads == [0]
        assert card.model_state == "ready"
    asyncio.run(run())


def _make_full_release_service(order, clock, **kw):
    spec = CardSpec(
        gpu=0,
        api_url="http://127.0.0.1:27860",
        control_url="http://127.0.0.1:27861",
        control_token="tok-0",
        container="mineru-web-0",
    )
    lease = FakeLeaseClient(order=order)
    control = FakeControl(order=order)
    service = MultiCardService(
        {0: spec},
        _settings(idle_grace_s=15, auto_unload=True, auto_release_lease=True,
                  lease_release_grace_s=0, full_vram_release=True, **kw),
        FakeConfig(allowed=(0,)),
        lease,
        control,
        clock=lambda: clock["t"],
    )
    return service, lease, control


def test_idle_grace_15s_then_full_release_and_lease_release():
    """空闲 15 秒保持 ready+租约；到点后 unload → 重启容器全释放 → 退租。"""
    async def run():
        order = []
        clock = {"t": 1000.0}
        service, lease, control = _make_full_release_service(order, clock)
        restarts = []
        starts = []

        async def fake_start(card):
            starts.append(card.spec.gpu)
            order.append(f"start:{card.spec.gpu}")
            return True

        async def fake_stop(card):
            restarts.append(card.spec.gpu)
            order.append(f"stop:{card.spec.gpu}")
            control.loaded.discard(card.spec.gpu)
            return True

        service._start_container = fake_start
        service._stop_container = fake_stop
        card = await service.acquire_for_work()
        await service.release_inflight(0)
        card.tasks["t1"] = "completed"
        card.last_active = clock["t"]

        # 14 秒：保持 ready + 租约（即使 auto_release_lease=1 也不能提前退租）
        clock["t"] += 14
        await service.tick_once()
        assert card.model_state == "ready"
        assert card.lease is not None
        assert lease.released == [] and control.unloads == [] and restarts == []

        # 15 秒：卸载 → 容器重启清掉主进程 CUDA 上下文 → 退租
        clock["t"] += 1
        await service.tick_once()
        assert control.unloads == [0]
        assert restarts == [0]
        assert lease.released == [0]
        assert card.model_state == "idle" and card.lease is None
        assert [x for x in order if x.endswith(":0")] == [
            "lease:0", "start:0", "load:0", "unload:0", "stop:0", "release:0"
        ]
        # 下次任务：重新拿租约 → docker start → load
        again = await service.acquire_for_work()
        assert again is card and card.model_state == "ready"
        assert lease.acquired == [0, 0]
        assert starts == [0, 0]
        await service.release_inflight(0)
    asyncio.run(run())


def test_new_work_within_grace_cancels_idle_release():
    async def run():
        order = []
        clock = {"t": 1000.0}
        service, lease, control = _make_full_release_service(order, clock)
        restarts = []

        async def fake_start(card):
            return True

        async def fake_stop(card):
            restarts.append(card.spec.gpu)
            return True

        service._start_container = fake_start
        service._stop_container = fake_stop
        card = await service.acquire_for_work()
        await service.release_inflight(0)
        card.tasks["t1"] = "completed"
        card.last_active = clock["t"]

        clock["t"] += 10
        await service.tick_once()
        assert control.unloads == []
        # 10 秒时来新任务：复用 ready 卡，不卸载
        again = await service.acquire_for_work()
        assert again is card and again.model_state == "ready"
        await service.register_tasks(0, ["t2"])
        await service.release_inflight(0)
        clock["t"] += 10
        await service.tick_once()
        assert control.unloads == [] and lease.released == [] and restarts == []
        assert card.model_state == "ready" and card.lease is not None

        # 新任务完成后再等满 15 秒才释放
        card.tasks["t2"] = "completed"
        card.last_active = clock["t"]
        clock["t"] += 15
        await service.tick_once()
        assert control.unloads == [0] and restarts == [0] and lease.released == [0]
        assert card.model_state == "idle" and card.lease is None
    asyncio.run(run())


def test_multi_card_idle_release_independent():
    """GPU0 组空闲全释放+退租，不影响仍在忙/驻留的 GPU1 组。"""
    async def run():
        order = []
        clock = {"t": 1000.0}
        lease = FakeLeaseClient(order=order)
        control = FakeControl(order=order)
        specs = {g: CardSpec(
            gpu=g,
            api_url=f"http://127.0.0.1:{27860 + g * 2}",
            control_url=f"http://127.0.0.1:{27861 + g * 2}",
            control_token=f"tok-{g}",
            container=f"mineru-web-{g}",
        ) for g in (0, 1)}
        service = MultiCardService(
            specs,
            _settings(idle_grace_s=15, auto_unload=True, auto_release_lease=True,
                      lease_release_grace_s=0, full_vram_release=True, per_card_capacity=1),
            FakeConfig(allowed=(0, 1)),
            lease,
            control,
            clock=lambda: clock["t"],
        )
        restarts = []

        async def fake_start(card):
            return True

        async def fake_stop(card):
            restarts.append(card.spec.gpu)
            control.loaded.discard(card.spec.gpu)
            return True

        service._start_container = fake_start
        service._stop_container = fake_stop
        # 并发两个任务，分别落在 GPU0 / GPU1
        c0 = await service.acquire_for_work()
        await service.register_tasks(0, ["t0"])
        await service.release_inflight(0)
        c1 = await service.acquire_for_work()
        assert c0.spec.gpu == 0 and c1.spec.gpu == 1
        await service.register_tasks(1, ["t1"])
        await service.release_inflight(1)

        # GPU0 完成，GPU1 仍在处理
        c0.tasks["t0"] = "completed"
        c0.last_active = clock["t"]
        clock["t"] += 15
        await service.tick_once()
        assert control.unloads == [0] and restarts == [0] and lease.released == [0]
        assert service.cards[0].model_state == "idle" and service.cards[0].lease is None
        assert service.cards[1].model_state == "ready" and service.cards[1].lease is not None
        assert service.cards[1].busy == 1
    asyncio.run(run())


def test_full_release_restart_failure_keeps_lease_until_retry():
    async def run():
        order = []
        clock = {"t": 1000.0}
        service, lease, control = _make_full_release_service(order, clock)
        attempts = []

        async def fake_start(card):
            return True

        async def flaky_stop(card):
            attempts.append(card.spec.gpu)
            return len(attempts) > 1

        service._start_container = fake_start
        service._stop_container = flaky_stop
        card = await service.acquire_for_work()
        await service.release_inflight(0)
        card.tasks["t1"] = "completed"
        card.last_active = clock["t"]
        clock["t"] += 15
        await service.tick_once()
        # 卸载成功但容器重启失败：不释放租约，进入 error 退避重试
        assert control.unloads == [0]
        assert lease.released == []
        assert card.model_state == "error" and card.lease is not None
        assert "full_release_stop_failed" in (card.last_error or "")
        # 重试成功后才释放租约
        clock["t"] += 5
        await service.tick_once()
        assert attempts == [0, 0]
        assert lease.released == [0]
        assert card.model_state == "idle" and card.lease is None
    asyncio.run(run())


def test_load_cards_rejects_unsafe_container_names(tmp_path):
    import json
    from multicard.config import load_cards

    base = {
        "gpu": 0,
        "api_url": "http://127.0.0.1:27860",
        "control_url": "http://127.0.0.1:27861",
        "control_token": "tok",
    }
    for bad in ("-v", "--help", "中文容器", "a b", "../x", "x;rm"):
        p = tmp_path / "cards.json"
        p.write_text(json.dumps({"cards": {"0": {**base, "container": bad}}}), encoding="utf-8")
        with pytest.raises(ValueError):
            load_cards(p)
    p.write_text(json.dumps({"cards": {"0": {**base, "container": "mineru-web-0"}}}), encoding="utf-8")
    assert load_cards(p)[0].container == "mineru-web-0"


def test_unload_all_rejects_unloading_card():
    async def run():
        service, lease, control, _ = _make_service(auto_unload=False)
        card = await service.acquire_for_work()
        await service.release_inflight(0)
        card.model_state = "unloading"
        status, body = await service.unload_all()
        assert status == 409 and body["error"] == "busy"
        assert 0 in body["busy_gpus"]
        assert lease.released == []
    asyncio.run(run())


def test_error_retry_backoff_starts_from_completion_time():
    async def run():
        service, lease, control, clock = _make_service()
        card = await service.acquire_for_work()
        await service.release_inflight(0)
        card.model_state = "error"
        original = control.unload

        async def slow_fail(spec):
            clock["t"] += 100
            raise RuntimeError("unload_failed")

        control.unload = slow_fail
        await service._retry_error_card(card, clock["t"])
        # 退避必须从实际完成时刻起算，而不是 tick 开始时的旧 now
        assert card.model_state == "error"
        assert card.next_try_at >= clock["t"] + 2.0
        control.unload = original
        card.next_try_at = clock["t"] + 1000
        await service.tick_once()
        assert control.unloads == []
    asyncio.run(run())


def test_restart_container_requires_explicit_unloaded_health(monkeypatch):
    from contextlib import suppress

    async def run():
        order = []
        clock = {"t": 1000.0}
        service, lease, control = _make_full_release_service(order, clock)
        calls = []

        class Proc:
            returncode = 0

            async def wait(self):
                return 0

        async def fake_exec(*args, **kwargs):
            calls.append(args)
            return Proc()

        health_seq = [
            {},
            {"ok": False, "model_loaded": False, "state": "unloaded"},
            {"ok": True, "model_loaded": False, "state": "loaded"},
            {"ok": True, "model_loaded": False, "state": "unloaded", "gpu_mem_mb": 256},
            {"ok": True, "model_loaded": False, "state": "unloaded", "gpu_mem_mb": 0},
        ]
        idx = {"i": 0}

        async def fake_health(spec):
            i = min(idx["i"], len(health_seq) - 1)
            idx["i"] += 1
            return health_seq[i]

        async def fast_sleep(_s):
            return None

        control.health = fake_health
        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
        monkeypatch.setattr(asyncio, "sleep", fast_sleep)
        ok = await service._restart_container(service.cards[0])
        assert ok is True
        assert calls and calls[0][:3] == ("docker", "restart", "--")
        assert idx["i"] == 5

    asyncio.run(run())


def test_start_container_skips_docker_when_control_healthy(monkeypatch):
    """loaded_hot/运行中的容器控制面已健康时，不能误跑 docker start 或等待 unloaded。"""
    async def run():
        order = []
        clock = {"t": 1000.0}
        service, lease, control = _make_full_release_service(order, clock)
        control.loaded.add(0)  # 模拟 loaded_hot：模型已在显存

        async def fail_exec(*args, **kwargs):
            raise AssertionError("should not run docker start")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", fail_exec)
        assert await service._start_container(service.cards[0]) is True
    asyncio.run(run())


def test_start_container_runs_docker_start_when_stopped(monkeypatch):
    async def run():
        order = []
        clock = {"t": 1000.0}
        service, lease, control = _make_full_release_service(order, clock)
        control.loaded.discard(0)
        calls = []
        started = {"v": False}

        class Proc:
            returncode = 0

            async def wait(self):
                return 0

        async def fake_exec(*args, **kwargs):
            calls.append(args)
            started["v"] = True
            return Proc()

        async def health(spec):
            if not started["v"]:
                raise RuntimeError("connection refused")
            return {"ok": True, "model_loaded": False, "state": "unloaded"}

        async def fake_sleep(_s):
            return None

        control.health = health
        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
        monkeypatch.setattr(asyncio, "sleep", fake_sleep)
        assert await service._start_container(service.cards[0]) is True
        assert calls and calls[0][:3] == ("docker", "start", "--")
    asyncio.run(run())


def test_confirm_vram_released_requires_stopped_and_no_container_gpu_procs():
    async def run():
        order = []
        clock = {"t": 1000.0}
        service, lease, control = _make_full_release_service(order, clock)
        card = service.cards[0]
        cid = "a" * 64
        outputs = {
            "Id": (0, cid + "\n"),
            "State.Running": (0, "false\n"),
            "apps": (0, "123, 256 MiB\n456, 128 MiB\n"),
        }

        async def fake_exec(cmd, timeout=10.0):
            if cmd[:2] == ["docker", "inspect"]:
                if "{{.Id}}" in cmd:
                    return outputs["Id"]
                return outputs["State.Running"]
            return outputs["apps"]

        service._exec_capture = fake_exec
        service._proc_cgroup = lambda pid: f"0::/docker/{cid}" if pid == 123 else "0::/system.slice/other"
        # 仍有一个属于该容器的 GPU 进程 → 未确认
        assert await service._confirm_vram_released(card) is False
        # 其它进程不算
        service._proc_cgroup = lambda pid: "0::/system.slice/other"
        assert await service._confirm_vram_released(card) is True
        # 容器仍在运行 → 未确认
        outputs["State.Running"] = (0, "true\n")
        assert await service._confirm_vram_released(card) is False
        outputs["State.Running"] = (0, "false\n")
        # nvidia-smi 查询失败 → fail-closed
        outputs["apps"] = (1, "")
        assert await service._confirm_vram_released(card) is False
        # 无法解析 PID 的 GPU 进程 → fail-closed
        outputs["apps"] = (0, "[N/A], 10 MiB\n")
        assert await service._confirm_vram_released(card) is False
        # 进程 cgroup 不可读（可能刚退出/无权限）→ fail-closed，下一轮重试
        outputs["apps"] = (0, "123, 256 MiB\n")
        service._proc_cgroup = lambda pid: None
        assert await service._confirm_vram_released(card) is False
    asyncio.run(run())


def test_health_reports_running_and_queued_per_card():
    async def run():
        service, lease, control, _ = _make_service()
        card = await service.acquire_for_work()
        await service.release_inflight(0)
        card.tasks.update({"t1": "processing", "t2": "processing", "t3": "queued", "t4": "queued"})
        h = service.health()
        assert h["serving"] == 2
        assert h["waiting"] >= 2
        c = h["cards"][0]
        assert c["running_tasks"] == 2 and c["queued_tasks"] == 2
        assert c["active"] == 2
        # 队列中还有任务时 busy 仍 >0，不能触发空闲停止
        assert card.busy >= 4
    asyncio.run(run())


def test_health_counts_inflight_and_never_reports_idle():
    async def run():
        service, lease, control, _ = _make_service()
        card = service.cards[0]
        card.model_state = "ready"
        card.inflight = 1
        h = service.health()
        assert h["state"] == "serving"
        assert h["serving"] >= 1
        assert h["inflight_total"] == 1
        assert h["cards"][0]["inflight"] == 1
    asyncio.run(run())


def _placement_headers(gpu: int = 0, *, workers: int = 2, mem: int = 0, group_id: str | None = None,
                       placement_id: str = "plc_test123", domain: str = "OCR"):
    from multicard.placement import make_group_id
    gid = group_id or make_group_id(domain, [gpu])
    return {
        "X-Aster-Placement-Id": placement_id,
        "X-Aster-Request-Id": "req_123",
        "X-Aster-Attempt-Id": "att_123",
        "X-Aster-Model": "mineru",
        "X-Aster-Group-Id": gid,
        "X-Aster-Gpus": f"[{gpu}]",
        "X-Aster-Workers": str(workers),
        "X-Aster-Mem-Budget-Mb": str(mem),
    }


def test_make_group_id_matches_aster(monkeypatch):
    from multicard.placement import make_group_id
    assert make_group_id("OCR", [0]) == "grp-791aa08d4e1b2bec721fe571e9ed77b183bd4482"
    assert make_group_id("OCR", [1]) == "grp-1cbcfc80b5cc141fcd2170f7a27f21c567cdcb3c"


def test_parse_placement_headers_rejects_mismatch():
    from multicard.placement import PlacementRejected, parse_placement_headers
    base = dict(domain="OCR", expected_model="mineru", known_gpus={0, 1}, allowed_gpus=(0, 1),
                workers=2, mem_budget_mb=0)
    req = parse_placement_headers(_placement_headers(1), **base)
    assert req.gpu == 1
    assert req.group_id == "grp-1cbcfc80b5cc141fcd2170f7a27f21c567cdcb3c"
    assert req.workers == 2 and req.mem_budget_mb == 0
    for bad, code in [
        (_placement_headers(0, group_id="grp-wrong"), "group_mismatch"),
        (_placement_headers(0, workers=1), "workers_mismatch"),
        (_placement_headers(0, mem=10), "mem_budget_mismatch"),
        ({**_placement_headers(0), "X-Aster-Model": "other"}, "model_mismatch"),
        ({}, "bad_placement_id"),
    ]:
        with pytest.raises(PlacementRejected) as ei:
            parse_placement_headers(bad, **base)
        assert ei.value.status_code == 400
        assert ei.value.reason == code


def test_center_placement_adopt_shared_lease_and_refcount():
    async def run():
        service, lease, control, clock = _make_service(
            center_placement=True, workers=2, idle_grace_s=15
        )
        service.config.allowed_gpus = (0,)
        service._start_container = lambda card: _truthy()
        card = await service.acquire_for_placed_work(_placement_headers(0, placement_id="plc_a"))
        assert card.spec.gpu == 0 and card.lease.lease_id == "L-adopt" and card.placement_refs == 1
        assert card.inflight == 1
        assert card.pending_adopts == 0
        assert lease.adopt_calls[0]["group_id"] == "grp-791aa08d4e1b2bec721fe571e9ed77b183bd4482"
        assert lease.adopt_calls[0]["workers"] == 2 and lease.adopt_calls[0]["mem_budget_mb"] == 0
        # 第二个同卡请求共享同一租约/epoch
        card2 = await service.acquire_for_placed_work(_placement_headers(0, placement_id="plc_b"))
        assert card2 is card and card.placement_refs == 2 and card.inflight == 2
        assert len(lease.acquired) == 0  # center mode 不再调用旧 lease/acquire
        await service.release_inflight(0); await service.release_inflight(0)
        await service.release_placement_ref(0); await service.release_placement_ref(0)
        assert card.placement_refs == 0
        # 集群内仍有任务/引用时不因 15s 空闲停容器
        card.placement_refs = 1
        card.last_active = clock["t"] - 100
        await service.tick_once()
        assert control.unloads == []
        card.placement_refs = 0
        clock["t"] += 16
        await service.tick_once()
        assert control.unloads == [0] and lease.released == [0]
    asyncio.run(run())


async def _truthy():
    return True


def test_center_placement_queue_full_and_adopt_rejected(monkeypatch):
    async def run():
        from multicard.lease import AdoptError
        from multicard.placement import PlacementRejected
        from multicard.service import ServiceError
        service, lease, control, _ = _make_service(center_placement=True, workers=2, max_queue_per_card=1)
        service.config.allowed_gpus = (0,)
        card = service.cards[0]
        card.inflight = 1
        with pytest.raises(PlacementRejected) as ei:
            await service.acquire_for_placed_work(_placement_headers(0))
        assert ei.value.status_code == 429 and ei.value.reason == "queue_full"
        assert lease.adopt_calls == []
        card.inflight = 0
        lease.adopt_error = AdoptError(404, "gone")
        with pytest.raises(PlacementRejected) as ei:
            await service.acquire_for_placed_work(_placement_headers(0))
        assert ei.value.status_code == 400
        assert card.pending_adopts == 0
        lease.adopt_error = AdoptError(None, "timeout")
        with pytest.raises(ServiceError) as ei:
            await service.acquire_for_placed_work(_placement_headers(0))
        assert ei.value.status_code == 503 and ei.value.code == "adopt_unknown"
        assert card.pending_adopts == 0
    asyncio.run(run())


def test_heartbeat_models_per_card_fields():
    service, lease, control, _ = _make_service(center_placement=True, workers=2)
    service.config.allowed_gpus = (0, 1)
    service.cards[0].model_state = "ready"
    service.cards[0].lease = Lease(0, "L", 1, 0.0, 900, "grp", immortal=True)
    service.cards[0].tasks = {"t1": "processing", "t2": "processing", "t3": "queued"}
    service.cards[1].model_state = "idle"
    models = service.heartbeat_models()
    assert [m["group_id"] for m in models] == [
        "grp-791aa08d4e1b2bec721fe571e9ed77b183bd4482",
        "grp-1cbcfc80b5cc141fcd2170f7a27f21c567cdcb3c",
    ]
    assert models[0]["active"] == 2 and models[0]["queue"] == 1
    assert models[0]["loaded"] is True and models[0]["actual_gpus"] == [0]
    assert models[1]["loaded"] is False and models[1]["actual_gpus"] == [] and models[1]["available"] is True
    assert models[0]["workers"] == 2 and models[0]["placement_adopt"] == 1 and models[0]["center_placement"] == 1
    assert models[0]["oldest_wait_s"] >= 0


def test_controller_app_center_placement_adopt_and_strip_headers():
    async def run():
        import httpx
        from multicard.app import create_app
        order = []
        lease = FakeLeaseClient(order=order)
        control = FakeControl(order=order)
        settings = _settings(center_placement=True, workers=2)
        cfg = FakeConfig(allowed=(0,))
        service = MultiCardService({0: _spec(0)}, settings, cfg, lease, control, clock=lambda: 1000.0)
        seen_headers = []

        def handler(request: httpx.Request):
            seen_headers.append(dict(request.headers))
            return httpx.Response(200, json={"task_ids": ["t1"]})

        proxy_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        app = create_app(service, settings, proxy_client=proxy_client)
        transport = httpx.ASGITransport(app=app)
        hdrs = {**_placement_headers(0, placement_id="plc_app1"), "content-type": "multipart/form-data; boundary=x"}
        async with httpx.AsyncClient(transport=transport, base_url="http://ctrl") as client:
            # 缺受信头：adopt 前直接拒绝，不转发上游
            r = await client.post("/api/upload_with_progress", content=b"x")
            assert r.status_code == 400
            body = r.json()
            assert body["error"] == "not_admitted" and body["executed"] is False and body["placement_id"] == ""
            assert seen_headers == []
            # 合法 placement：adopt 后转发到指定卡，X-Aster-* 不泄漏给卡容器
            r = await client.post("/api/upload_with_progress", content=b"x", headers=hdrs)
            assert r.status_code == 200
            data = r.json()
            assert data["task_ids"] == ["obj_t1"]  # 返回前注册并替换为全局 ID
            assert data["object_ids"] == ["obj_t1"]
            assert data["urls"] == ["/ocr/mineru/api/task/obj_t1"]
            assert data["zip_ids"] == ["obj_t1"] and len(data["zip_urls"]) == 1
            assert lease.adopt_calls and lease.adopt_calls[0]["placement_id"] == "plc_app1"
            assert lease.acquired == []  # 不调用旧 acquire
            assert seen_headers and not any(k.lower().startswith("x-aster-") for k in seen_headers[0])
            assert lease.registered and lease.registered[0]["placement_id"] == "plc_app1"
            card = service.cards[0]
            assert card.placement_refs == 0 and card.inflight == 0
            # 错误 group 被拒绝
            bad = {**hdrs, "X-Aster-Group-Id": "grp-wrong"}
            r = await client.post("/api/upload_with_progress", content=b"x", headers=bad)
            assert r.status_code == 400 and r.json()["error"] == "not_admitted"
    asyncio.run(run())


def test_yield_leases_blocks_new_admission_and_releases_when_idle():
    async def run():
        from multicard.placement import PlacementRejected
        service, lease, control, clock = _make_service(
            center_placement=True, workers=2, idle_grace_s=15
        )
        service.config.allowed_gpus = (0,)
        card = await service.acquire_for_placed_work(_placement_headers(0, placement_id="plc_y1"))
        await service.release_inflight(0)
        await service.release_placement_ref(0)
        # 中心 yield 当前租约：停止新接单
        await service._handle_yield_leases([{"lease_id": "L-adopt", "epoch": 7, "group_id": card.lease.group_id, "gpus": [0]}])
        assert card.yield_requested is True
        with pytest.raises(PlacementRejected) as ei:
            await service.acquire_for_placed_work(_placement_headers(0, placement_id="plc_y2"))
        assert ei.value.status_code == 503 and ei.value.reason == "yielding"
        assert lease.adopt_calls and len(lease.adopt_calls) == 1
        # 引用/任务归零后不等 15 秒立即卸载+退租，并清除 yield 标记
        await service.tick_once()
        assert control.unloads == [0] and lease.released == [0]
        assert card.model_state == "idle" and card.lease is None and card.yield_requested is False
    asyncio.run(run())


def test_post_adopt_lease_mismatch_releases_new_lease_and_keeps_existing():
    async def run():
        from multicard.lease import Lease
        from multicard.service import ServiceError
        service, lease, control, _ = _make_service(center_placement=True, workers=2)
        service.config.allowed_gpus = (0,)
        card = service.cards[0]
        existing = Lease(0, "L-existing", 1, 0.0, 900, "grp-existing", immortal=True)
        card.lease = existing
        card.model_state = "ready"
        with pytest.raises(ServiceError) as ei:
            await service.acquire_for_placed_work(_placement_headers(0, placement_id="plc_m1"))
        assert ei.value.code == "lease_mismatch" and ei.value.status_code == 503
        assert card.lease is existing
        # 未安装的新 adopt 租约已尽力归还
        assert lease.released == [0]
    asyncio.run(run())


def test_placement_zip_and_output_object_registration():
    async def run():
        service, lease, control, _ = _make_service(center_placement=True, workers=2)
        service.config.allowed_gpus = (0,)
        service._start_container = lambda card: _truthy()
        card = await service.acquire_for_placed_work(_placement_headers(0, placement_id="plc_obj1"))
        await service.release_inflight(0)
        await service.release_placement_ref(0)
        mapped = await service.register_placement_objects("plc_obj1", ["tid-1"])
        assert mapped[0]["object_id"] == "obj_tid-1"
        assert "tid-1" in service.zip_objects
        regs = lease.registered[-1]["objects"]
        assert [o["kind"] for o in regs] == ["task", "zip"]
        assert regs[0]["local_path"] == "/api/task/tid-1"
        assert regs[1]["local_path"] == "/api/download_zip?task_id=tid-1"

        class Resp:
            def json(self):
                return [{
                    "task_id": "tid-1", "status": "completed",
                    "result_path": "./output/file_parse_abc/doc/vlm",
                }]

        async def fake_get(_url):
            return Resp()

        service.control_client_http_get = fake_get
        await service._poll_card(0, card)
        assert "tid-1" in service._report_pending
        assert service._output_reg_pending and service._output_reg_pending[0]["top"] == "file_parse_abc"
        await service._flush_reports_and_objects()
        assert lease.reported and lease.reported[-1][0]["status"] == "completed"
        out_regs = [o for call in lease.registered for o in call["objects"] if o["kind"] == "output"]
        assert out_regs and out_regs[-1]["local_path"] == "/output/raw/file_parse_abc"
        assert "file_parse_abc" in service.output_objects
    asyncio.run(run())


def test_register_objects_ownership_conflict_and_output_cleanup():
    async def run():
        from multicard.lease import LeaseError
        service, lease, control, _ = _make_service(center_placement=True, workers=2)
        service.config.allowed_gpus = (0,)
        await service.register_placement_objects("plc_ownerA", ["tid-x"])
        with pytest.raises(LeaseError) as ei:
            await service.register_placement_objects("plc_ownerB", ["tid-x"])
        assert "ownership" in str(ei.value)
        assert service.task_placements["tid-x"] == "plc_ownerA"
        # 模拟 output 注册并验证 forget 清理 output 映射/seen/pending
        service._output_reg_pending.append({"tid": "tid-x", "top": "file_parse_abc", "placement_id": "plc_ownerA"})
        await service._flush_reports_and_objects()
        assert "file_parse_abc" in service.output_objects
        assert service._task_output_top.get("tid-x") == "file_parse_abc"
        service._forget_task_objects("tid-x")
        assert "tid-x" not in service.task_objects
        assert "tid-x" not in service._output_reg_seen
        assert "file_parse_abc" not in service.output_objects
        assert "file_parse_abc" not in service._output_object_urls
    asyncio.run(run())


def test_prune_task_objects_only_terminal_and_inactive():
    service, lease, control, _ = _make_service(center_placement=True, workers=2)
    service.config.allowed_gpus = (0,)
    for i in range(3):
        tid = f"tid-{i}"
        service.task_objects[tid] = f"obj-{i}"
        service._object_to_tid[f"obj-{i}"] = tid
        service._reported_status[tid] = "processing"
    # 卡上仍有活动任务：不能淘汰
    service.cards[0].tasks["tid-0"] = "processing"
    service._reported_status["tid-1"] = "completed"
    service._reported_status["tid-2"] = "completed"
    service._prune_task_objects(max_items=2)
    assert "tid-0" in service.task_objects  # active 不淘汰
    assert "tid-1" not in service.task_objects  # 已终态且不在卡任务中可淘汰
    assert "tid-2" in service.task_objects


def test_stale_task_reports_failed_once_and_not_overwrite_terminal_pending():
    async def run():
        service, lease, control, clock = _make_service(center_placement=True, workers=2)
        service.config.allowed_gpus = (0,)
        card = service.cards[0]
        tid = "tid-vanish"
        card.tasks[tid] = "processing"
        card.task_since[tid] = clock["t"]
        card.task_last_seen[tid] = clock["t"]
        service.task_objects[tid] = "obj-v"
        service._object_to_tid["obj-v"] = tid
        service._reported_status[tid] = "processing"
        service._report_pending[tid] = "completed"  # 已有终态待上报，不能被 failed 覆盖

        class Resp:
            def json(self):
                return []

        async def fake_get(_url):
            return Resp()

        service.control_client_http_get = fake_get
        clock["t"] += 10
        await service._poll_card(0, card)
        assert service._report_pending.get(tid) == "completed"
        # 正常无 pending 终态时才上报 failed
        service._report_pending.pop(tid, None)
        card.tasks[tid] = "processing"
        card.task_since[tid] = clock["t"]
        card.task_last_seen[tid] = clock["t"]
        clock["t"] += 10
        await service._poll_card(0, card)
        assert service._report_pending.get(tid) == "failed"
    asyncio.run(run())


def test_extract_task_id_supports_center_object_id_query():
    assert extract_task_id("/api/download_zip", "object_id=tid-9") == "tid-9"
    assert extract_task_id("/api/download_zip", "task_id=tid-8") == "tid-8"
    assert extract_task_id("/api/tasks", "object_id=x") is None


def test_center_task_links_and_read_refs_hold_unload():
    async def run():
        service, lease, control, clock = _make_service(center_placement=True, workers=2)
        service.config.allowed_gpus = (0,)
        card = service.cards[0]
        card.model_state = "ready"
        card.lease = Lease(gpu=0, lease_id="L0", epoch=3, expires_at=10**12, ttl_s=900, group_id="grp-x")
        card.read_refs = 1
        card.read_base_active = clock["t"]
        card.read_hold_started = clock["t"]
        clock["t"] += 100
        assert await service._unload_and_release(card) is False
        assert card.model_state == "ready"

        await service.begin_read(0)
        assert card.read_refs == 2
        await service.end_read(0)
        await service.end_read(0)
        assert card.read_refs == 0
        card.last_active = clock["t"]

        service.task_objects["tid-1"] = "obj_task1"
        service._object_to_tid["obj_task1"] = "tid-1"
        service.zip_objects["tid-1"] = "obj_zip1"
        service._task_output_top["tid-1"] = "file_parse_abc"
        service.output_objects["file_parse_abc"] = "obj_out1"
        links = await service.center_task_links("tid-1")
        assert links["task_object_id"] == "obj_task1"
        assert links["zip_object_id"] == "obj_zip1"
        assert links["zip_url"] == "/ocr/mineru/api/download_zip?object_id=obj_zip1"
        assert links["output_object_id"] == "obj_out1"
        assert links["output_url"] == "/ocr/mineru/output/raw/obj_out1"
        assert await service.task_for_object_id("obj_zip1") == "tid-1"
        assert await service.task_for_output_top("file_parse_abc") == "tid-1"
        # 非中心模式不返回映射
        service.settings = _settings(center_placement=False)
        assert await service.center_task_links("tid-1") == {}
    asyncio.run(run())


def test_proxy_injects_center_links_and_routes_object_id_and_output():
    import httpx
    from fastapi.testclient import TestClient
    from multicard.app import create_app

    async def run():
        service, lease, control, _ = _make_service(center_placement=True, workers=2)
        settings = _settings(center_placement=True, workers=2)
        service.map_task("tid-1", 0)
        service.task_objects["tid-1"] = "obj_task1"
        service._object_to_tid["obj_task1"] = "tid-1"
        service.zip_objects["tid-1"] = "obj_zip1"
        service._task_output_top["tid-1"] = "file_parse_abc"
        service.output_objects["file_parse_abc"] = "obj_out1"
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((request.method, request.url.path, request.url.query.decode()))
            if request.url.path == "/api/task/tid-1":
                return httpx.Response(200, json={"task_id": "tid-1", "status": "completed",
                                                 "result_path": "./output/file_parse_abc/doc/vlm"})
            return httpx.Response(200, content=b"DATA", headers={"content-type": "application/octet-stream"})

        proxy_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        app = create_app(service, settings, proxy_client=proxy_client)
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                r = await client.get("/api/task/tid-1")
                assert r.status_code == 200
                data = r.json()
                assert data["_center"]["zip_object_id"] == "obj_zip1"
                assert data["_center"]["zip_url"] == "/ocr/mineru/api/download_zip?object_id=obj_zip1"
                assert data["_center"]["output_object_id"] == "obj_out1"
                assert service.cards[0].read_refs == 0

                r = await client.get("/api/download_zip?object_id=tid-1")
                assert r.status_code == 200 and r.content == b"DATA"
                assert seen[-1][1] == "/api/download_zip"
                assert seen[-1][2] == "task_id=tid-1"

                r = await client.get("/output/raw/file_parse_abc/doc/vlm/doc.md")
                assert r.status_code == 200 and r.content == b"DATA"
                assert seen[-1][1] == "/output/raw/file_parse_abc/doc/vlm/doc.md"
        finally:
            await proxy_client.aclose()
    asyncio.run(run())


def test_proxy_rejects_unknown_object_id_and_rewrites_download():
    import httpx
    from multicard.app import create_app

    async def run():
        service, lease, control, _ = _make_service(center_placement=True, workers=2)
        settings = _settings(center_placement=True, workers=2)
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((request.url.path, request.url.query.decode()))
            return httpx.Response(200, content=b"ZIP")

        proxy_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        app = create_app(service, settings, proxy_client=proxy_client)
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                r = await client.get("/api/download_zip?object_id=obj_" + "f" * 32)
                assert r.status_code == 400
                assert seen == []
                # 已注册 zip 对象：全局 obj -> 本地 task_id，且 object_id 必须改写为 task_id
                service.map_task("tid-9", 0)
                service.zip_objects["tid-9"] = "obj_" + "e" * 32
                r = await client.get("/api/download_zip?object_id=obj_" + "e" * 32)
                assert r.status_code == 200
                assert seen[-1] == ("/api/download_zip", "task_id=tid-9")
        finally:
            await proxy_client.aclose()
    asyncio.run(run())


def test_sequential_reads_cannot_extend_idle_beyond_read_touch_max():
    import dataclasses

    async def run():
        service, lease, control, clock = _make_service(center_placement=True, workers=2)
        service.settings = dataclasses.replace(service.settings, read_touch_max_s=10.0)
        card = service.cards[0]
        card.last_active = clock["t"]
        card.read_base_active = clock["t"]
        for _ in range(4):
            clock["t"] += 5
            await service.begin_read(0)
            await service.end_read(0, touch=True)
        # 只读最多把 last_active 推到基准 + 10s，不能无限续命
        assert card.last_active == card.read_base_active + 10.0
        assert clock["t"] == card.read_base_active + 20.0
        # 真实工作活跃重置基准
        service._mark_work_active(card, clock["t"])
        assert card.last_active == clock["t"]
        assert card.read_base_active == clock["t"]
    asyncio.run(run())


def test_query_task_id_on_arbitrary_path_does_not_touch_idle_timer():
    import httpx
    from multicard.app import create_app

    async def run():
        service, lease, control, clock = _make_service(center_placement=True, workers=2)
        settings = _settings(center_placement=True, workers=2)
        service.map_task("tid-q", 0)
        card = service.cards[0]
        card.model_state = "ready"
        card.last_active = clock["t"]
        card.read_base_active = clock["t"]
        clock["t"] += 5

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"ok": True})

        proxy_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        app = create_app(service, settings, proxy_client=proxy_client)
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                r = await client.get("/api/version?task_id=tid-q")
                assert r.status_code == 200
                assert card.last_active == clock["t"] - 5
                # 真正的任务路由 /api/task/tid-q 2xx 才刷新
                r = await client.get("/api/task/tid-q")
                assert r.status_code == 200
                assert card.last_active == clock["t"]
        finally:
            await proxy_client.aclose()
    asyncio.run(run())


def test_persisted_state_and_static_reads_after_container_stop(tmp_path):
    import io
    import zipfile
    import httpx
    from fastapi.testclient import TestClient
    from multicard.app import create_app

    async def run():
        host = tmp_path / "host_out"
        top = "file_parse_abc"
        result_dir = host / top / "doc" / "vlm"
        (result_dir / "source").mkdir(parents=True)
        (result_dir / "doc.md").write_text("# persisted", encoding="utf-8")
        (result_dir / "source" / "x.pdf").write_bytes(b"%PDF-1.4")
        spec = CardSpec(gpu=0, api_url="http://127.0.0.1:27860", control_url="http://127.0.0.1:27861",
                        control_token="tok", container="mineru-web-0", host_output_dir=str(host))
        state_file = tmp_path / "state.json"
        settings = _settings(center_placement=True, workers=2, state_file=str(state_file))
        config = FakeConfig(allowed=(0,), server_id="srv-70")
        lease = FakeLeaseClient()
        control = FakeControl()
        clock = {"t": 1000.0}
        service = MultiCardService({0: spec}, settings, config, lease, control, clock=lambda: clock["t"])
        service.config.allowed_gpus = (0,)
        await service.register_placement_objects("plc_1", ["tid-1"])

        class Resp:
            def json(self):
                return [{
                    "task_id": "tid-1", "filename": "x.pdf", "size": 10,
                    "status": "completed", "result_path": f"./output/{top}/doc/vlm",
                }]

        async def fake_get(_url):
            return Resp()

        service.control_client_http_get = fake_get
        await service._poll_card(0, service.cards[0])
        await service._flush_reports_and_objects()
        assert state_file.is_file()
        assert (state_file.stat().st_mode & 0o777) == 0o600
        assert "tid-1" in service.task_records

        # 模拟控制器重启：从宿主机状态文件恢复任务索引与对象映射
        service2 = MultiCardService({0: spec}, settings, config, lease, control, clock=lambda: clock["t"])
        assert service2.task_record("tid-1")["filename"] == "x.pdf"
        assert service2.task_map["tid-1"] == 0
        assert service2.zip_objects["tid-1"] == "obj_tid-1"
        assert service2.output_objects[top] == f"obj_{top}"
        assert await service2.resolve_object_reference("tid-1") == "tid-1"
        assert await service2.resolve_object_reference("obj_tid-1") == "tid-1"
        assert await service2.task_for_output_top(top) == "tid-1"
        links = await service2.center_task_links("tid-1")
        assert links["zip_object_id"] == "obj_tid-1"
        assert links["output_object_id"] == f"obj_{top}"

        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError(f"容器已停，不应访问引擎: {request.url}")

        proxy_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        app = create_app(service2, settings, proxy_client=proxy_client)
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                r = await client.get("/api/task/tid-1")
                assert r.status_code == 200
                detail = r.json()
                assert detail["_center"]["zip_object_id"] == "obj_tid-1"
                assert detail["filename"] == "x.pdf"

                r = await client.get("/api/download_zip?object_id=tid-1")
                assert r.status_code == 200 and r.headers["content-type"].startswith("application/zip")
                with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
                    assert f"{top}/doc/vlm/doc.md" in zf.namelist()
                    assert f"{top}/doc/vlm/source/x.pdf" in zf.namelist()

                r = await client.get(f"/output/raw/{top}/doc/vlm/doc.md")
                assert r.status_code == 200 and r.text == "# persisted"
                # 未登记/越界路径不能读
                r = await client.get("/output/raw/other_top/secret.txt")
                assert r.status_code in (400, 404, 502, 503)
        finally:
            await proxy_client.aclose()
    asyncio.run(run())


def test_read_hold_and_touch_use_absolute_baseline():
    import dataclasses

    async def run():
        service, lease, control, clock = _make_service(center_placement=True, workers=2)
        service.settings = dataclasses.replace(
            service.settings, read_touch_max_s=10.0, read_hold_max_s=300.0
        )
        card = service.cards[0]
        # 没有真实工作基准时，只读不能延长 last_active
        card.last_active = 100.0
        card.read_base_active = 0.0
        clock["t"] = 200.0
        await service.begin_read(0)
        await service.end_read(0, touch=True)
        assert card.last_active == 100.0
        assert service._read_block_active(card, clock["t"]) is False

        # 基准+续命预算耗尽后，新 burst 的 read_refs 也不能继续阻止卸载
        card.read_base_active = 100.0
        card.last_active = 100.0
        clock["t"] = 115.0
        await service.begin_read(0)
        assert service._read_block_active(card, clock["t"]) is False
        await service.end_read(0, touch=True)
        assert card.last_active == 110.0  # 最多推到基准+预算，不再继续增长
        clock["t"] = 130.0
        await service.begin_read(0)
        await service.end_read(0, touch=True)
        assert card.last_active == 110.0

        # 预算内只读可续命，但 acquisition/release 的 _touch_active 不重置基准
        card.read_base_active = 100.0
        card.last_active = 100.0
        clock["t"] = 105.0
        await service.begin_read(0)
        assert service._read_block_active(card, clock["t"]) is True
        await service.end_read(0, touch=True)
        assert card.last_active == 105.0
        clock["t"] = 106.0
        service._touch_active(card, clock["t"])
        assert card.read_base_active == 100.0
        assert card.last_active == 106.0
        clock["t"] = 115.0
        await service.begin_read(0)
        assert service._read_block_active(card, clock["t"]) is False
        await service.end_read(0, touch=False)
    asyncio.run(run())


def test_controller_pushes_source_result_to_08_and_gates_unload(tmp_path):
    import httpx

    async def run():
        host = tmp_path / "host_out"
        top = "file_parse_push"
        result_dir = host / top / "doc" / "vlm"
        (result_dir / "source").mkdir(parents=True)
        (result_dir / "doc.md").write_text("# push", encoding="utf-8")
        (result_dir / "source" / "x.pdf").write_bytes(b"%PDF-1.4 push")
        spec = CardSpec(gpu=0, api_url="http://127.0.0.1:27860", control_url="http://127.0.0.1:27861",
                        control_token="tok", container="mineru-web-0", host_output_dir=str(host))
        settings = _settings(
            center_placement=True, workers=2, state_file=str(tmp_path / "state.json"),
            ingest_url="http://08.local/internal/ingest/task", ingest_token="ingest-tok",
        )
        config = FakeConfig(allowed=(0,), server_id="srv-70")
        lease = FakeLeaseClient()
        control = FakeControl()
        clock = {"t": 1000.0}
        service = MultiCardService({0: spec}, settings, config, lease, control, clock=lambda: clock["t"])
        service.config.allowed_gpus = (0,)
        card = service.cards[0]
        card.model_state = "ready"
        card.lease = Lease(gpu=0, lease_id="L0", epoch=1, expires_at=10**12, ttl_s=900, group_id="grp-x")
        card.last_active = clock["t"]
        card.read_base_active = clock["t"]
        await service.register_placement_objects("plc_p", ["tid-p"])

        class Resp:
            def json(self):
                return [{
                    "task_id": "tid-p", "filename": "x.pdf", "size": 15,
                    "status": "completed", "result_path": f"./output/{top}/doc/vlm",
                }]

        async def fake_get(_url):
            return Resp()

        service.control_client_http_get = fake_get
        await service._poll_card(0, card)
        assert "tid-p" in service._push_pending
        assert service._has_pending_push(0) is True
        clock["t"] += 100
        assert await service._unload_and_release(card) is False

        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["path"] = request.url.path
            seen["token"] = request.headers.get("x-ingest-token")
            seen["content_type"] = request.headers.get("content-type", "")
            body = request.content
            seen["body"] = body
            return httpx.Response(200, json={"ok": True, "task_id": "obj_tid-p"})

        push_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        service._push_http = push_client
        try:
            await service._push_once()
        finally:
            await push_client.aclose()
            service._push_http = None
        assert seen["path"] == "/internal/ingest/task"
        assert seen["token"] == "ingest-tok"
        assert "multipart/form-data" in seen["content_type"]
        body = seen["body"]
        assert b'name="meta"' in body
        assert b'"task_id": "obj_tid-p"' in body
        assert b'"result_rel": "file_parse_push/doc/vlm"' in body
        assert b'"source_name": "x.pdf"' in body
        assert b'name="result"' in body and b'filename="tid-p.zip"' in body
        assert b'name="source"' in body and b'filename="x.pdf"' in body
        assert b"PK\x03\x04" in body  # 结果 ZIP 已随 multipart 发送
        assert service.task_records["tid-p"]["pushed"] is True
        assert "tid-p" not in service._push_pending
        assert service._has_pending_push(0) is False
        # 确认 ACK 后空闲计时被刷新（从确认时刻起重新给 15s）
        assert card.last_active == clock["t"]
    asyncio.run(run())


def test_proxy_root_returns_local_service_info_without_engine():
    import httpx
    from multicard.app import create_app

    async def run():
        service, lease, control, _ = _make_service(center_placement=True, workers=2)
        settings = _settings(center_placement=True, workers=2)
        called = []

        def handler(request: httpx.Request) -> httpx.Response:
            called.append(str(request.url))
            return httpx.Response(500)

        proxy_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        app = create_app(service, settings, proxy_client=proxy_client)
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                r = await client.get("/")
                assert r.status_code == 200
                data = r.json()
                assert data["ok"] is True and data["service"] == "mineru"
                assert data["health"] == "/ocr/mineru/health"
                assert called == []
        finally:
            await proxy_client.aclose()
    asyncio.run(run())


def test_warm_release_only_releases_lease_and_keeps_model():
    async def run():
        service, lease, control, clock = _make_service(
            center_placement=True, workers=2,
            auto_unload=False, auto_release_lease=True, lease_release_grace_s=15.0,
        )
        card = service.cards[0]
        card.model_state = "ready"
        card.lease = Lease(gpu=0, lease_id="L-warm", epoch=2, expires_at=10**12, ttl_s=900, group_id="grp-x")
        card.last_active = clock["t"]
        card.read_base_active = clock["t"]
        control.loaded.add(0)
        await service._tick_card(card, clock["t"] + 14)
        assert card.lease is not None and 0 not in lease.released
        await service._tick_card(card, clock["t"] + 16)
        assert card.lease is None
        assert card.model_state == "loaded_hot"
        assert 0 in lease.released
        assert control.loads == [] and control.unloads == []
        assert 0 in control.loaded
    asyncio.run(run())


def test_warm_hot_reuse_skips_cleaner_start_and_load():
    async def run():
        service, lease, control, clock = _make_service(
            center_placement=True, workers=2,
            auto_unload=False, auto_release_lease=True,
        )
        class BadCleaner:
            async def gpu_processes(self, gpu):
                return [{"pid": 1, "used_mb": 12000, "own": True, "starttime": "1"}]

            async def clean(self, gpu):
                raise AssertionError("warm 复用不应调用 cleaner")
        service.cleaner = BadCleaner()
        card = service.cards[0]
        card.model_state = "loaded_hot"
        card.lease = None
        card.last_active = clock["t"]
        card.read_base_active = clock["t"]
        control.loaded.add(0)

        async def bad_start(_card):
            raise AssertionError("warm 复用不应 docker start")
        service._start_container = bad_start
        card = await service.acquire_for_placed_work(_placement_headers(0, placement_id="plc_hot"))
        assert card.model_state == "ready"
        assert card.lease is not None and card.lease.lease_id == "L-adopt"
        assert control.loads == []
        assert 0 in control.loaded
        await service.release_inflight(0)
        await service.release_placement_ref(0)
    asyncio.run(run())


def test_unhealthy_warm_cold_reloads_after_cleanup():
    async def run():
        service, lease, control, clock = _make_service(
            center_placement=True, workers=2,
            auto_unload=False, auto_release_lease=True,
        )
        card = service.cards[0]
        card.model_state = "loaded_hot"
        card.lease = None
        card.last_active = clock["t"]
        # control.loaded 未包含 0：模拟 warm 容器/模型已不可用
        card = await service.acquire_for_placed_work(_placement_headers(0, placement_id="plc_cold"))
        assert card.model_state == "ready"
        assert card.lease is not None and card.lease.lease_id == "L-adopt"
        assert control.loads == [0]
        await service.release_inflight(0)
        await service.release_placement_ref(0)
    asyncio.run(run())


def test_unload_all_scoped_gpu_only():
    async def run():
        service, lease, control, clock = _make_service(center_placement=True, workers=2)
        c0, c1 = service.cards[0], service.cards[1]
        c0.model_state = c1.model_state = "ready"
        c0.lease = Lease(gpu=0, lease_id="L0", epoch=1, expires_at=10**12, ttl_s=900, group_id="grp-0")
        c1.lease = Lease(gpu=1, lease_id="L1", epoch=1, expires_at=10**12, ttl_s=900, group_id="grp-1")
        control.loaded.update({0, 1})
        status, body = await service.unload_all(gpus={0})
        assert status == 200 and body["ok"] is True
        assert [c["gpu"] for c in body["cards"]] == [0]
        assert c0.model_state == "idle" and c0.lease is None
        assert c1.model_state == "ready" and c1.lease is not None
        assert control.unloads == [0]
        assert 0 not in control.loaded and 1 in control.loaded
    asyncio.run(run())


def test_warm_liveness_clears_externally_stopped_container():
    async def run():
        service, lease, control, clock = _make_service(
            center_placement=True, workers=2,
            auto_unload=False, auto_release_lease=True,
        )
        card = service.cards[0]
        card.model_state = "loaded_hot"
        card.lease = None
        card.warm_check_at = 0.0
        # 健康时保持 warm
        control.loaded.add(0)
        await service._tick_card(card, clock["t"] + 1)
        assert card.model_state == "loaded_hot"
        # 外部 docker stop/模型丢失：健康返回 unloaded -> 清理回 idle
        control.loaded.discard(0)
        card.warm_check_at = 0.0
        await service._tick_card(card, clock["t"] + 10)
        assert card.model_state == "idle"
    asyncio.run(run())


def test_control_unload_route_accepts_gpus_and_rejects_unknown():
    import httpx
    from fastapi.testclient import TestClient
    from multicard.app import create_app

    async def run():
        service, lease, control, _ = _make_service(center_placement=True, workers=2)
        settings = _settings(center_placement=True, workers=2, status_token="tok")
        card = service.cards[0]
        card.model_state = "loaded_hot"
        card.lease = None
        control.loaded.add(0)
        proxy_client = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(500)))
        app = create_app(service, settings, proxy_client=proxy_client)
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                r = await client.post("/control/unload", json={"gpus": [0]})
                assert r.status_code == 401
                r = await client.post("/control/unload", json={"gpus": [9]}, headers={"X-Control-Token": "tok"})
                assert r.status_code == 400
                r = await client.post("/control/unload", json={"gpus": [0]}, headers={"X-Control-Token": "tok"})
                assert r.status_code == 200 and r.json()["ok"] is True
                assert card.model_state == "idle"
        finally:
            await proxy_client.aclose()
    asyncio.run(run())


def test_working_card_is_not_unloaded_or_lease_released():
    async def run():
        service, lease, control, clock = _make_service(center_placement=True, workers=2)
        card = service.cards[0]
        card.model_state = "ready"
        card.lease = Lease(gpu=0, lease_id="L-busy", epoch=1, expires_at=10**12, ttl_s=900, group_id="grp-x")
        control.loaded.add(0)
        card.tasks["tid-busy"] = "processing"
        # /control/unload 必须拒绝正在工作的卡
        status, body = await service.unload_all(gpus={0})
        assert status == 409 and body.get("error") == "busy"
        assert 0 in body.get("busy_gpus", [])
        assert card.model_state == "ready" and card.lease is not None
        assert control.unloads == []
        # 租约丢失时也不能中断工作
        await service.handle_lease_lost(card, card.lease)
        assert card.model_state == "ready"
        assert card.lease is not None
        assert control.unloads == []
        # 工作结束后再处理租约丢失
        card.tasks.pop("tid-busy", None)
        await service.handle_lease_lost(card, card.lease)
        assert card.model_state == "idle" and card.lease is None
        assert control.unloads == [0]
    asyncio.run(run())


def test_unload_all_protects_inflight_read():
    async def run():
        service, lease, control, clock = _make_service(center_placement=True, workers=2)
        card = service.cards[0]
        card.model_state = "ready"
        card.lease = Lease(gpu=0, lease_id="L-read", epoch=1, expires_at=10**12, ttl_s=900, group_id="grp-x")
        control.loaded.add(0)
        card.read_base_active = clock["t"]
        await service.begin_read(0)
        status, body = await service.unload_all(gpus={0})
        assert status == 409 and body.get("error") == "busy"
        assert control.unloads == []
        assert card.model_state == "ready" and card.lease is not None
        await service.end_read(0, touch=False)
    asyncio.run(run())


def test_lease_lost_pending_blocks_new_admission_and_marks_unavailable():
    async def run():
        service, lease, control, clock = _make_service(center_placement=True, workers=2)
        card = service.cards[0]
        card.model_state = "ready"
        card.lease = Lease(gpu=0, lease_id="L-lost", epoch=1, expires_at=10**12, ttl_s=900, group_id="grp-x")
        control.loaded.add(0)
        card.tasks["tid-busy"] = "processing"
        await service.handle_lease_lost(card, card.lease)
        assert card.lease_lost_pending is True
        assert card.model_state == "ready"
        h = {m["group_id"]: m for m in service.heartbeat_models()}
        from multicard.placement import make_group_id
        assert h[make_group_id("OCR", [0])]["available"] is False
        with pytest.raises(Exception):
            await service.acquire_for_placed_work(_placement_headers(0, placement_id="plc_lost"))
        card.tasks.pop("tid-busy", None)
        await service._tick_card(card, clock["t"] + 1)
        assert card.model_state == "idle" and card.lease is None
        assert card.lease_lost_pending is False
    asyncio.run(run())


def test_placed_adopt_race_with_lease_lost_pending_rejected():
    async def run():
        from multicard.placement import PlacementRejected
        service, lease, control, _ = _make_service(center_placement=True, workers=2)
        service.config.allowed_gpus = (0,)
        card = service.cards[0]
        orig_adopt = lease.adopt

        async def adopt_and_mark(payload):
            res = await orig_adopt(payload)
            card.lease_lost_pending = True
            return res

        lease.adopt = adopt_and_mark
        with pytest.raises(PlacementRejected) as ei:
            await service.acquire_for_placed_work(_placement_headers(0, placement_id="plc_race"))
        assert ei.value.status_code == 503 and ei.value.reason == "lease_lost"
        assert card.pending_adopts == 0
        assert card.lease is None
        assert card.placement_refs == 0 and card.inflight == 0
        assert 0 in lease.released  # 未安装的新租约归还中心
    asyncio.run(run())


def test_release_lease_keep_model_blocked_by_placement_refs_or_reservation():
    async def run():
        service, lease, control, clock = _make_service(
            center_placement=True, workers=2,
            auto_unload=False, auto_release_lease=True, lease_release_grace_s=0,
        )
        card = service.cards[0]
        card.model_state = "ready"
        card.lease = Lease(gpu=0, lease_id="L-a", epoch=1, expires_at=10**12, ttl_s=900, group_id="grp-x")
        card.placement_refs = 1
        assert await service._release_lease_keep_model(card) is False
        card.placement_refs = 0
        card.reserved_by = object()
        assert await service._release_lease_keep_model(card) is False
        assert card.lease is not None and lease.released == []
    asyncio.run(run())


def test_loaded_hot_new_adopted_lease_not_released_by_tick():
    async def run():
        service, lease, control, clock = _make_service(center_placement=True, workers=2)
        card = service.cards[0]
        card.model_state = "loaded_hot"
        new_lease = Lease(gpu=0, lease_id="L-new", epoch=9, expires_at=10**12, ttl_s=900, group_id="grp-x")
        card.lease = new_lease
        card.release_retry_at = 0.0
        control.loaded.add(0)
        await service._tick_card(card, clock["t"] + 1)
        assert card.lease is new_lease
        assert 0 not in lease.released
        assert card.model_state == "loaded_hot"
    asyncio.run(run())


def test_pending_adopt_blocks_warm_lease_release():
    async def run():
        service, lease, control, clock = _make_service(
            center_placement=True, workers=2,
            auto_unload=False, auto_release_lease=True, lease_release_grace_s=0,
        )
        card = service.cards[0]
        card.model_state = "ready"
        card.lease = Lease(gpu=0, lease_id="L-a", epoch=1, expires_at=10**12, ttl_s=900, group_id="grp-x")
        card.pending_adopts = 1
        assert await service._release_lease_keep_model(card) is False
        assert card.model_state == "ready" and card.lease is not None
        assert 0 not in lease.released
        card.pending_adopts = 0
        assert await service._release_lease_keep_model(card) is True
        assert card.model_state == "loaded_hot" and card.lease is None
        assert 0 in lease.released
    asyncio.run(run())


def test_hot_reuse_cleans_foreign_processes_on_target_gpu():
    async def run():
        class ForeignCleaner(FakeCleaner):
            async def gpu_processes(self, gpu: int):
                return [{"pid": 2, "used_mb": 5000, "own": False, "starttime": "2"}]

        cleaner = ForeignCleaner(ok=True)
        service, lease, control, clock = _make_service(
            center_placement=True, workers=2,
            auto_unload=False, auto_release_lease=True, cleaner=cleaner,
        )
        card = service.cards[0]
        card.model_state = "loaded_hot"
        card.lease = None
        card.worker_loaded = [True]
        control.loaded.add(0)
        card = await service.acquire_for_placed_work(_placement_headers(0, placement_id="plc_foreign"))
        assert cleaner.calls == [0]
        assert control.loads == []
        assert card.pending_adopts == 0
        assert card.model_state == "ready" and card.lease is not None
        await service.release_inflight(0)
        await service.release_placement_ref(0)
    asyncio.run(run())


class FakeMultiControl:
    """按 control_url 区分同卡多个模型实例的伪控制面。"""
    def __init__(self):
        self.loaded: set[str] = set()
        self.loads: list[str] = []
        self.unloads: list[str] = []

    async def load(self, spec):
        self.loads.append(spec.control_url)
        self.loaded.add(spec.control_url)
        return {"ok": True, "loaded": True}

    async def unload(self, spec):
        self.unloads.append(spec.control_url)
        self.loaded.discard(spec.control_url)
        return {"ok": True, "released": True}

    async def health(self, spec):
        loaded = spec.control_url in self.loaded
        return {"ok": True, "model_loaded": loaded, "state": "loaded" if loaded else "unloaded"}

    async def aclose(self):
        pass


def _multi_worker_spec(gpu: int = 0, out_a: str = "", out_b: str = "") -> CardSpec:
    from multicard.config import WorkerSpec
    workers = (
        WorkerSpec(gpu=gpu, api_url="http://127.0.0.1:27860", control_url="http://127.0.0.1:27861",
                   control_token="tok-a", container="mineru-web-0a", host_output_dir=out_a, concurrency=2),
        WorkerSpec(gpu=gpu, api_url="http://127.0.0.1:27870", control_url="http://127.0.0.1:27871",
                   control_token="tok-b", container="mineru-web-0b", host_output_dir=out_b, concurrency=2),
    )
    return CardSpec(gpu=gpu, api_url=workers[0].api_url, control_url=workers[0].control_url,
                    control_token=workers[0].control_token, container=workers[0].container,
                    host_output_dir=out_a, workers=workers)


def test_load_cards_multi_worker_config(tmp_path):
    import json
    from multicard.config import load_cards

    payload = {"cards": {"0": {"gpu": 0, "workers": [
        {"api_url": "http://127.0.0.1:27860", "control_url": "http://127.0.0.1:27861",
         "control_token": "a", "container": "mineru-web-0a", "host_output_dir": "/tmp/a", "concurrency": 2},
        {"api_url": "http://127.0.0.1:27870", "control_url": "http://127.0.0.1:27871",
         "control_token": "b", "container": "mineru-web-0b", "host_output_dir": "/tmp/b", "concurrency": 2},
    ]}}}
    p = tmp_path / "cards.json"
    p.write_text(json.dumps(payload), encoding="utf-8")
    cards = load_cards(p)
    assert len(cards[0].worker_specs()) == 2
    assert cards[0].capacity(2) == 4
    # 重复容器拒绝
    bad = {"cards": {"0": {"gpu": 0, "workers": [
        {"api_url": "http://127.0.0.1:27860", "control_url": "http://127.0.0.1:27861",
         "control_token": "a", "container": "same"},
        {"api_url": "http://127.0.0.1:27870", "control_url": "http://127.0.0.1:27871",
         "control_token": "b", "container": "same"},
    ]}}}
    p.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(ValueError):
        load_cards(p)


def test_multi_worker_capacity_heartbeat_placement_and_tasks(monkeypatch, tmp_path):
    from multicard.placement import make_group_id, parse_placement_headers, PlacementRejected
    from multicard.service import MultiCardService

    async def run():
        out_a = tmp_path / "wa"
        out_b = tmp_path / "wb"
        (out_a / "top_a").mkdir(parents=True)
        (out_b / "top_b").mkdir(parents=True)
        spec = _multi_worker_spec(0, str(out_a), str(out_b))
        settings = _settings(center_placement=True, workers=2, per_card_capacity=2, auto_unload=False)
        cfg = FakeConfig(allowed=(0,))
        lease = FakeLeaseClient()
        control = FakeMultiControl()
        service = MultiCardService({0: spec}, settings, cfg, lease, control, clock=lambda: 1000.0)
        card = service.cards[0]
        assert service.card_capacity(card) == 4
        hb = service.heartbeat_models()
        assert len(hb) == 1 and hb[0]["workers"] == 4

        headers = {
            "X-Aster-Placement-Id": "plc_m1", "X-Aster-Request-Id": "req-1", "X-Aster-Attempt-Id": "att-1",
            "X-Aster-Model": "mineru", "X-Aster-Group-Id": make_group_id("OCR", [0]),
            "X-Aster-Gpus": "[0]", "X-Aster-Workers": "4", "X-Aster-Mem-Budget-Mb": "0",
        }
        # workers 必须按卡容量 4 校验
        parse_placement_headers(headers, domain="OCR", expected_model="mineru",
                                known_gpus={0}, allowed_gpus=(0,), workers={0: 4}, mem_budget_mb=0)
        with pytest.raises(PlacementRejected):
            parse_placement_headers(headers, domain="OCR", expected_model="mineru",
                                    known_gpus={0}, allowed_gpus=(0,), workers={0: 2}, mem_budget_mb=0)

        # 冷激活：前 2 并发只加载第一个模型（A）；第二个模型不启动
        card = await service.acquire_for_work()
        assert card.model_state == "ready"
        assert control.loads == ["http://127.0.0.1:27861"]
        service._ensure_worker_lists(card)
        assert card.worker_loaded == [True, False]
        # 前两个并发请求都选 A
        idx1 = await service.acquire_worker(card)
        idx2 = await service.acquire_worker(card)
        assert (idx1, idx2) == (0, 0)
        # 第 3 个并发（A 的 2 并发已满）才加载 B；A 已在加载完成后才加载 B
        idx3 = await service.acquire_worker(card)
        assert idx3 == 1
        assert control.loads == ["http://127.0.0.1:27861", "http://127.0.0.1:27871"]
        assert card.worker_loaded == [True, True]
        for idx in (0, 0, 1):
            await service.release_worker_inflight(0, idx)
        loaded_specs = service._loaded_worker_specs(card)
        assert await service._warm_engine_ready(card, workers=loaded_specs) is True
        control.loaded.discard("http://127.0.0.1:27871")
        assert await service._warm_engine_ready(card, workers=loaded_specs) is False

        # 任务归属 worker：登记/负载均衡/持久记录/输出目录按 worker 区分
        await service.register_tasks(0, ["t_a", "t_b"], worker=0)
        assert service.task_worker["t_a"] == 0 and service.task_worker["t_b"] == 0
        await service.register_tasks(0, ["t_c"], worker=1)
        assert service.task_worker["t_c"] == 1
        # B 加载后：按负载分配（A 1 个任务、B 空闲 -> 选 B；A 满载 2 -> 仍选 B）
        card.tasks["t_a"] = "processing"
        card.tasks["t_b"] = "completed"
        card.tasks["t_c"] = "completed"
        idx = await service.acquire_worker(card)
        assert idx == 1
        await service.release_worker_inflight(0, idx)
        card.tasks["t_b"] = "processing"  # A 满载 2
        idx2 = await service.acquire_worker(card)
        assert idx2 == 1
        await service.release_worker_inflight(0, idx2)
        service.task_records["t_a"]["task"]["result_path"] = "./output/top_a/vlm"
        service.task_records["t_c"]["task"]["result_path"] = "./output/top_b/vlm"
        assert service.task_top_dir("t_a") == (out_a / "top_a").resolve()
        assert service.task_top_dir("t_c") == (out_b / "top_b").resolve()
        assert service.task_output_root("t_a") == out_a.resolve()
        assert service.task_output_root("t_c") == out_b.resolve()

        # 卸载遍历两个实例（重新标记双实例 loaded）
        control.loaded.update({"http://127.0.0.1:27861", "http://127.0.0.1:27871"})
        ok, err = await service._unload_model(card, timeout=5.0)
        assert ok is True and err is None
        assert sorted(control.unloads) == ["http://127.0.0.1:27861", "http://127.0.0.1:27871"]

    asyncio.run(run())


def test_proxy_multi_worker_upload_and_task_routing(monkeypatch):
    import httpx
    from multicard.app import create_app
    from multicard.service import MultiCardService

    async def run():
        spec = _multi_worker_spec(0, "", "")
        settings = _settings(status_token="ctrl-secret", center_placement=False, workers=2)
        cfg = FakeConfig(allowed=(0,))
        lease = FakeLeaseClient()
        control = FakeMultiControl()
        service = MultiCardService({0: spec}, settings, cfg, lease, control, clock=lambda: 1000.0)
        seen = []

        def handler(request: httpx.Request):
            seen.append((request.url.port, request.url.path))
            path = request.url.path
            port = request.url.port
            upload_counter = handler.upload_counter
            if path == "/api/upload_with_progress":
                if port == 27860:
                    upload_counter["w0"] += 1
                    tid = f"t_w0_{upload_counter['w0']}"
                else:
                    upload_counter["w1"] += 1
                    tid = f"t_w1_{upload_counter['w1']}"
                return httpx.Response(200, json={"task_ids": [tid]})
            if path.startswith("/api/task/"):
                tid = path.rsplit("/", 1)[-1]
                return httpx.Response(200, json={"task_id": tid, "status": "completed"})
            if path == "/api/tasks":
                return httpx.Response(200, json=[])
            return httpx.Response(404, json={"error": "not found"})
        handler.upload_counter = {"w0": 0, "w1": 0}

        proxy_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        app = create_app(service, settings, proxy_client=proxy_client)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://ctrl") as client:
            try:
                r = await client.post("/api/upload_with_progress", content=b"x",
                                      headers={"content-type": "multipart/form-data; boundary=x"})
                assert r.status_code == 200 and r.json()["task_ids"] == ["t_w0_1"]
                r = await client.post("/api/upload_with_progress", content=b"x",
                                      headers={"content-type": "multipart/form-data; boundary=x"})
                assert r.status_code == 200 and r.json()["task_ids"] == ["t_w0_2"]
                # 前两个请求只加载并使用 A；第 3 个请求触发按需加载 B
                assert service.task_worker["t_w0_1"] == 0 and service.task_worker["t_w0_2"] == 0
                assert [x for x in control.loads if x.endswith("27861")] == ["http://127.0.0.1:27861"]
                assert [x for x in control.loads if x.endswith("27871")] == []
                r = await client.post("/api/upload_with_progress", content=b"x",
                                      headers={"content-type": "multipart/form-data; boundary=x"})
                assert r.status_code == 200 and r.json()["task_ids"] == ["t_w1_1"]
                assert service.task_worker["t_w1_1"] == 1
                assert control.loads == ["http://127.0.0.1:27861", "http://127.0.0.1:27871"]

                r = await client.get("/api/task/t_w1_1")
                assert r.status_code == 200 and seen[-1] == (27870, "/api/task/t_w1_1")
            finally:
                await proxy_client.aclose()

    asyncio.run(run())


def test_multi_worker_stop_container_stops_every_worker_and_confirms(monkeypatch):
    from multicard.service import MultiCardService

    async def run():
        spec = _multi_worker_spec(0)
        settings = _settings(full_vram_release=True, workers=2)
        control = FakeMultiControl()
        service = MultiCardService({0: spec}, settings, FakeConfig(allowed=(0,)),
                                   FakeLeaseClient(), control, clock=lambda: 1000.0)
        card = service.cards[0]
        calls = []

        class Proc:
            returncode = 0

            async def wait(self):
                return 0

        async def fake_exec(*args, **kwargs):
            calls.append(args)
            return Proc()

        async def fake_running(container):
            return True

        confirmed = {"n": 0}

        async def fake_confirm(c):
            confirmed["n"] += 1
            return True

        async def fake_sleep(_s):
            return None

        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
        monkeypatch.setattr(asyncio, "sleep", fake_sleep)
        monkeypatch.setattr(service, "_container_running", fake_running)
        monkeypatch.setattr(service, "_confirm_vram_released", fake_confirm)
        assert await service._stop_container(card) is True
        stopped = [c[-1] for c in calls if c[:2] == ("docker", "stop")]
        assert stopped == ["mineru-web-0a", "mineru-web-0b"]
        assert confirmed["n"] == 1

    asyncio.run(run())


def test_multi_worker_lazy_second_load_serialized_and_warm_partial():
    from multicard.service import MultiCardService

    async def run():
        class SlowControl(FakeMultiControl):
            def __init__(self):
                super().__init__()
                self.b_load_calls = 0

            async def load(self, spec):
                if spec.control_url.endswith("27871"):
                    self.b_load_calls += 1
                    await asyncio.sleep(0.05)
                return await super().load(spec)

        spec = _multi_worker_spec(0, "", "")
        settings = _settings(center_placement=True, workers=2, auto_unload=False,
                             auto_release_lease=True, lease_release_grace_s=0)
        control = SlowControl()
        service = MultiCardService({0: spec}, settings, FakeConfig(allowed=(0,)),
                                   FakeLeaseClient(), control, clock=lambda: 1000.0)
        card = service.cards[0]

        # 未完成第一模型加载时，不允许加载第二模型
        card.model_state = "loading"
        service._ensure_worker_lists(card)
        card.worker_loaded = [False, False]
        assert await service.ensure_worker_loaded(card, 1) is False
        assert control.loads == []

        # 冷启动/首请求只加载 A
        card.model_state = "idle"
        card.lease = None
        card = await service.acquire_for_placed_work(_placement_headers(0, placement_id="plc_lazy1", workers=4))
        assert card.model_state == "ready"
        assert control.loads == ["http://127.0.0.1:27861"]
        assert card.worker_loaded == [True, False]

        # 空闲热退租只退租保留显存；仅 A 加载时热复用不会提前加载 B
        await service.release_inflight(0)
        await service.release_placement_ref(0)
        assert await service._release_lease_keep_model(card) is True
        assert card.model_state == "loaded_hot" and card.lease is None
        card = await service.acquire_for_placed_work(_placement_headers(0, placement_id="plc_lazy2", workers=4))
        assert card.model_state == "ready"
        assert control.loads == ["http://127.0.0.1:27861"]
        assert card.worker_loaded == [True, False]

        # 占满 A 的 2 并发后，有两个并发请求同时触发 B：只加载一次并都分配到 B
        await service.register_tasks(0, ["ta1", "ta2"], worker=0)
        results = await asyncio.gather(service.acquire_worker(card), service.acquire_worker(card))
        assert results == [1, 1]
        assert control.b_load_calls == 1
        assert control.loads == ["http://127.0.0.1:27861", "http://127.0.0.1:27871"]
        assert card.worker_loaded == [True, True]
        await service.release_inflight(0)

    asyncio.run(run())


def test_engine_control_load_timeout_allows_cold_dual_model():
    """冷加载 vLLM 可能超过 175s；默认引擎控制面 load 超时必须 >=300s。"""
    from src.control import service as control_service

    assert control_service.DEFAULT_LOAD_TIMEOUT_S >= 300.0
