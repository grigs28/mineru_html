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


def test_upload_rejects_disallowed_suffix(monkeypatch, tmp_path):
    import mineru_ui.app as ui

    monkeypatch.setattr(ui, "UPLOAD_DIR", tmp_path)
    client = TestClient(ui.app)
    r = client.post("/api/upload", files={"files": ("evil.html", b"<script>x</script>", "text/html")})
    assert r.status_code == 400


def test_error_codes_are_sanitized():
    from mineru_ui.app import ERROR_MESSAGES, _phase_status

    status, _, hint = _phase_status({"phase": "error", "error": "upstream_rejected"})
    assert status == "failed"
    assert hint == ERROR_MESSAGES["upstream_rejected"]
    assert "HTTP" not in hint and "Exception" not in hint


def test_upload_rejects_unknown_tier(monkeypatch, tmp_path):
    import mineru_ui.app as ui

    monkeypatch.setattr(ui, "UPLOAD_DIR", tmp_path)
    client = TestClient(ui.app)
    r = client.post(
        "/api/upload",
        files={"files": ("a.pdf", b"%PDF-1.4", "application/pdf")},
        data={"tier": "weird"},
    )
    assert r.status_code == 400


def test_external_task_upstream_and_delete(monkeypatch, tmp_path):
    import mineru_ui.app as ui

    monkeypatch.setattr(ui, "STATE", {})
    external_id = "c760409e-4608-4ac2-9b9e-4b34f82a816a"
    assert ui._require_upstream(external_id) == external_id

    client = TestClient(ui.app)
    r = client.delete(f"/api/task/{external_id}")
    assert r.status_code == 403
    r = client.post(f"/api/task/{external_id}/retry")
    assert r.status_code == 403


def test_local_settings_clamp(monkeypatch, tmp_path):
    import mineru_ui.app as ui

    monkeypatch.setattr(ui, "SETTINGS_FILE", tmp_path / "settings.json")
    assert ui._save_local_settings({"local_task_days": 0})["local_task_days"] == 1
    assert ui._save_local_settings({"local_task_days": "bad"})["local_task_days"] == 1
    assert ui._save_local_settings({"local_task_days": 45})["local_task_days"] == 45


def test_external_task_id_validation(monkeypatch):
    import pytest
    from fastapi import HTTPException
    import mineru_ui.app as ui

    monkeypatch.setattr(ui, "STATE", {})
    good = "c760409e-4608-4ac2-9b9e-4b34f82a816a"
    assert ui._require_upstream(good) == good
    for bad in ("../etc", "abc", "a/b", "id?x=1", "%2Fetc"):
        with pytest.raises(HTTPException):
            ui._require_upstream(bad)


def test_sanitize_engine_settings_allowlist():
    from mineru_ui.app import _sanitize_engine_settings

    assert _sanitize_engine_settings({
        "output_days": "30", "output_max_gb": 50, "task_days": 10,
        "evil": 1, "output_days_bad": 2,
    }) == {"output_days": 30, "output_max_gb": 50, "task_days": 10}


def test_prune_local_tasks_skips_unknown_created_at(monkeypatch, tmp_path):
    """旧记录缺少 created_at 时不能当作“很旧”直接删掉。"""
    import asyncio
    import mineru_ui.app as ui

    monkeypatch.setattr(ui, "STATE", {
        "legacy": {"id": "legacy", "phase": "lost", "source": str(tmp_path / "s.pdf")},
    })
    monkeypatch.setattr(ui, "_load_local_settings", lambda: {"local_task_days": 30})
    monkeypatch.setattr(ui, "_save_state", lambda: None)
    asyncio.run(ui._prune_local_tasks())
    assert "legacy" in ui.STATE


def test_asset_cache_and_gzip_helpers(monkeypatch):
    import asyncio
    import gzip
    import mineru_ui.app as ui
    from mineru_ui.app import _accepts_gzip, _asset_headers

    headers = _asset_headers()
    assert headers["Cache-Control"].startswith("private")
    assert "immutable" in headers["Cache-Control"]
    assert headers["Vary"] == "Accept-Encoding"

    body = b'{"pages":[]}' * 200

    async def run():
        out, gz_headers = await ui._maybe_gzip(body, "application/json", "gzip, br")
        assert gz_headers.get("Content-Encoding") == "gzip"
        assert gzip.decompress(out) == body

        small, small_headers = await ui._maybe_gzip(b"{}", "application/json", "gzip")
        assert "Content-Encoding" not in small_headers
        assert small == b"{}"

        plain, plain_headers = await ui._maybe_gzip(body, "image/jpeg", "gzip")
        assert "Content-Encoding" not in plain_headers

        # 超大响应不做压缩，避免占用事件循环/额外内存
        monkeypatch.setattr(ui, "_GZIP_MAX_BYTES", 64)
        big, big_headers = await ui._maybe_gzip(b"x" * 1024, "application/json", "gzip")
        assert "Content-Encoding" not in big_headers
        assert len(big) == 1024

    asyncio.run(run())

    # 明确拒绝 gzip 的客户端不能再收到压缩体
    assert _accepts_gzip("gzip;q=0") is False
    assert _accepts_gzip("br, gzip;q=0.5") is True
    assert _accepts_gzip("deflate") is False


def test_result_path_cache_reuses_upstream_status(monkeypatch):
    import asyncio
    import mineru_ui.app as ui

    calls = []

    async def fake_status(task_id):
        calls.append(task_id)
        return {"result_path": "./output/task_a/vlm"}

    monkeypatch.setattr(ui, "_merged_status", fake_status)
    monkeypatch.setattr(ui, "_RESULT_PATH_TTL", 600.0)
    ui._clear_result_path_cache()

    assert asyncio.run(ui._result_rel_for("task_a")) == "task_a/vlm"
    assert asyncio.run(ui._result_rel_for("task_a")) == "task_a/vlm"
    assert calls == ["task_a"]
