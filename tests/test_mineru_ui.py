"""MinerU 独立 UI（mineru_ui）的基础测试。"""
from fastapi.testclient import TestClient

from mineru_ui.app import _rel_output_path, app


def test_rel_output_path_variants():
    assert _rel_output_path("./output/a/vlm") == "a/vlm"
    assert _rel_output_path("/app/output/a/vlm") == "a/vlm"
    assert _rel_output_path("output/a/vlm") == "a/vlm"


def test_health():
    client = TestClient(app)
    assert client.get("/health").json() == {"ok": True}


def test_asset_rejects_traversal_and_bad_ext():
    client = TestClient(app)
    r = client.get("/api/task/x/asset", params={"path": "../../etc/passwd"})
    assert r.status_code == 400
    r = client.get("/api/task/x/asset", params={"path": "evil.exe"})
    assert r.status_code == 400


def test_batch_download_rejects_empty_and_too_many():
    client = TestClient(app)
    assert client.get("/api/download", params={"task_ids": ""}).status_code == 400
    too_many = ",".join(f"t{i}" for i in range(201))
    assert client.get("/api/download", params={"task_ids": too_many}).status_code == 400


def test_normalize_legacy_and_new_entries():
    from mineru_ui.app import _normalize_entry, _phase_status

    legacy = _normalize_entry("old-upstream-id", {"filename": "a.pdf"})
    assert legacy["upstream_id"] == "old-upstream-id"
    assert legacy["phase"] == "submitted"

    new = _normalize_entry("local-id", {"filename": "b.pdf", "phase": "uploaded"})
    assert new["upstream_id"] is None
    assert new["phase"] == "uploaded"

    assert _phase_status({"phase": "uploaded"})[0] == "uploaded"
    assert _phase_status({"phase": "submitting"})[0] == "waiting"
    assert _phase_status({"phase": "error", "error": "x"})[0] == "failed"
