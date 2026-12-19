"""50 MinerU 多服务器路由单元测试。"""
import pytest

from mineru_router.config import ServerSpec, load_servers
from mineru_router.state import (
    RouterState,
    aggregate_retention,
    extract_task_id,
    merge_file_lists,
    merge_task_lists,
    parse_task_ids,
    task_id_from_output_path,
)


def _servers():
    return [
        ServerSpec(id="srv-d314847b", name="71", url="http://192.168.0.71:5555", maintenance_token="t71"),
        ServerSpec(id="srv-70", name="70", url="http://192.168.0.70:5555", maintenance_token="t70"),
    ]


def test_load_servers_validation(tmp_path):
    p = tmp_path / "servers.json"
    p.write_text('{"servers":[{"id":"a","url":"http://127.0.0.1:5555"}]}', encoding="utf-8")
    servers = load_servers(p)
    assert servers[0].id == "a" and servers[0].name == "a"

    p.write_text('{"servers":[{"id":"a","url":"http://u:p@127.0.0.1:5555"}]}', encoding="utf-8")
    with pytest.raises(ValueError):
        load_servers(p)
    p.write_text('{"servers":[{"id":"a","url":"http://127.0.0.1:5555"},{"id":"a","url":"http://127.0.0.1:5556"}]}', encoding="utf-8")
    with pytest.raises(ValueError):
        load_servers(p)


def test_router_state_pick_distributes_and_reserves():
    state = RouterState(_servers())
    first = state.pick_server()
    second = state.pick_server()
    assert [first.name, second.name] == ["71", "70"]
    snap = state.snapshot()
    assert {s["name"]: s["reserved"] for s in snap["servers"]} == {"71": 1, "70": 1}
    state.register_tasks(first.id, ["t1"])
    state.release_reservation(first.id)
    state.register_tasks(second.id, ["t2"])
    state.release_reservation(second.id)
    # 轮询刷新精确 active 数
    state.ingest_tasks(first.id, [{"task_id": "t1", "status": "processing"}])
    state.ingest_tasks(second.id, [{"task_id": "t2", "status": "completed"}])
    third = state.pick_server()
    assert third.id == second.id  # 70 空闲，优先分到 70
    assert state.task_map == {"t1": first.id, "t2": second.id}
    state.release_reservation(third.id)


def test_router_state_markdown_helpers():
    assert extract_task_id("/api/task/abc-1", "") == "abc-1"
    assert extract_task_id("/api/task/abc-1/markdown", "") == "abc-1"
    assert extract_task_id("/download_progress/xyz", "") == "xyz"
    assert extract_task_id("/api/download_zip", "task_id=q1") == "q1"
    assert extract_task_id("/api/tasks", "") is None
    assert task_id_from_output_path("/output/raw/abc_1_x/vlm/a.jpg", {"abc-1": "srv-70"}) == "abc-1"
    assert parse_task_ids({"task_ids": ["a"]}) == ["a"]
    assert parse_task_ids({"task_id": "b"}) == ["b"]


def test_merge_and_retention_aggregation():
    tasks = merge_task_lists([[{"task_id": "a", "status": "completed"}], [{"task_id": "a", "status": "completed"}, {"task_id": "b"}]])
    assert [t["task_id"] for t in tasks] == ["a", "b"]
    files = merge_file_lists([[{"taskId": "a", "name": "1.pdf"}], [{"taskId": "a", "name": "1.pdf"}, {"taskId": "b", "name": "2.pdf"}]])
    assert [f["taskId"] for f in files] == ["a", "b"]
    agg = aggregate_retention([
        {"settings": {"output_days": 30}, "stats": {"dirs": 2, "files": 1, "bytes": 100}},
        {"settings": {"output_days": 10}, "stats": {"dirs": 3, "files": 4, "bytes": 200}},
    ])
    assert agg["settings"] == {"output_days": 30}
    assert agg["stats"] == {"dirs": 5, "files": 5, "bytes": 300}
    assert aggregate_retention([{"error": "x"}]) is None


def test_router_settings_no_size_cap_but_disk_guard(monkeypatch):
    from mineru_router.config import Settings
    monkeypatch.delenv("MINERU_ROUTER_MAX_BODY_BYTES", raising=False)
    monkeypatch.delenv("MINERU_ROUTER_MIN_FREE_BYTES", raising=False)
    s = Settings.from_env()
    assert s.max_body_bytes == 0
    assert s.min_free_bytes == 1024 ** 3
    assert s.body_timeout_s >= 1


def test_router_spool_disk_free_helper(monkeypatch, tmp_path):
    import mineru_router.app as app
    monkeypatch.setattr(app.shutil, "disk_usage", lambda p: type("D", (), {"free": 123})())
    assert app._spool_disk_free(str(tmp_path)) == 123


def test_router_disk_reserver_shared_budget(monkeypatch):
    import mineru_router.app as app
    from mineru_router.config import Settings
    settings = Settings(min_free_bytes=100, spool_dir="/tmp")
    monkeypatch.setattr(app, "_spool_disk_free", lambda p: 1000)
    r = app._DiskReserver(settings)
    # 可用 = 1000 - 100 = 900；并发预留不能超卖
    assert r.reserve(500) is True
    assert r.reserve(500) is False
    assert r.reserve(400) is True
    r.release(400)
    assert r.reserve(400) is True
    # 释放后重新可用
    r.release(900)
    assert r.reserved == 0


def test_router_settings_timeouts_and_concurrency_defaults(monkeypatch):
    from mineru_router.config import Settings
    for k in ("MINERU_ROUTER_BODY_TIMEOUT_S", "MINERU_ROUTER_BODY_TOTAL_TIMEOUT_S",
              "MINERU_ROUTER_HEADER_TIMEOUT_S", "MINERU_ROUTER_MAX_CONCURRENT"):
        monkeypatch.delenv(k, raising=False)
    s = Settings.from_env()
    assert s.body_timeout_s == 300.0
    assert s.body_total_timeout_s == 3600.0
    assert s.header_timeout_s == 30.0
    assert s.max_concurrent == 128
