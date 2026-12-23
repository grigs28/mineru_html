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
    monkeypatch.setattr(ui, "DISMISSED", set())
    monkeypatch.setattr(ui, "DISMISSED_FILE", tmp_path / "dismissed.json")
    external_id = "c760409e-4608-4ac2-9b9e-4b34f82a816a"
    assert ui._require_upstream(external_id) == external_id

    client = TestClient(ui.app)
    # 清空/删除对“外部 API 任务”生效：只在本 UI 隐藏并持久化，不删引擎侧记录
    r = client.delete(f"/api/task/{external_id}")
    assert r.status_code == 200
    assert external_id in ui.DISMISSED
    assert external_id in (tmp_path / "dismissed.json").read_text(encoding="utf-8")
    r = client.post(f"/api/task/{external_id}/retry")
    assert r.status_code == 403


def test_local_task_delete_dismisses_upstream(monkeypatch, tmp_path):
    import mineru_ui.app as ui

    upstream = "c760409e-4608-4ac2-9b9e-4b34f82a816a"
    source = tmp_path / "a.pdf"
    source.write_bytes(b"%PDF-1.4")
    monkeypatch.setattr(ui, "STATE", {
        "local-1": {"id": "local-1", "phase": "submitted", "upstream_id": upstream, "source": str(source)},
    })
    monkeypatch.setattr(ui, "DISMISSED", set())
    monkeypatch.setattr(ui, "DISMISSED_FILE", tmp_path / "dismissed.json")
    monkeypatch.setattr(ui, "_save_state", lambda: None)

    client = TestClient(ui.app)
    assert client.delete("/api/task/local-1").status_code == 200
    assert "local-1" not in ui.STATE
    # 本地记录删掉后，引擎侧同一任务不能以“外部任务”身份重新冒出来
    assert upstream in ui.DISMISSED
    assert not source.exists()


def test_list_tasks_filters_dismissed_external(monkeypatch, tmp_path):
    import asyncio
    import mineru_ui.app as ui

    dismissed = "c760409e-4608-4ac2-9b9e-4b34f82a816a"
    visible = "d860409e-4608-4ac2-9b9e-4b34f82a816b"

    class FakeResp:
        status_code = 200

        def json(self):
            return [
                {"task_id": dismissed, "filename": "old.pdf", "status": "completed"},
                {"task_id": visible, "filename": "new.pdf", "status": "completed"},
            ]

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, *a, **kw):
            return FakeResp()

    monkeypatch.setattr(ui, "STATE", {})
    monkeypatch.setattr(ui, "DISMISSED", {dismissed})
    monkeypatch.setattr(ui.httpx, "AsyncClient", FakeClient)
    out = asyncio.run(ui.list_tasks())["tasks"]
    assert [t["task_id"] for t in out] == [visible]
    assert out[0]["external"] is True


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


def test_file_drawer_actions_and_queue_batch_download_wired():
    """文件管理每行复选框 + 删除选择/全部清除；任务队列批量打包下载图标。"""
    from pathlib import Path

    base = Path(__file__).resolve().parent.parent / "mineru_ui" / "static"
    html = (base / "index.html").read_text(encoding="utf-8")
    js = (base / "app.js").read_text(encoding="utf-8")
    css = (base / "style.css").read_text(encoding="utf-8")

    for el_id in ("taskBatchDownload", "fileDeleteSelected", "fileClearAll"):
        assert f'id="{el_id}"' in html, el_id
        assert f"el.{el_id}" in js, el_id
    # 每行都渲染复选框（不再因 external 跳过）
    assert 'class="file-check"' in js
    assert "task-check-placeholder" not in js
    # 打包下载走统一的 /api/download?task_ids=
    assert "task_ids=" in js
    # 行内复选框不收缩
    assert ".file-row .file-check" in css


def test_external_cache_persists_result_and_serves_locally(monkeypatch, tmp_path):
    """外部 API 任务结果缓存到 08：上游停容器后仍在列表且可看 markdown/asset/下载。"""
    import asyncio
    import io
    import json
    import zipfile
    import mineru_ui.app as ui
    from fastapi.testclient import TestClient

    tid = "11111111-1111-4111-8111-111111111111"
    rel = f"file_parse_{tid.replace('-', '')}/doc/vlm"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"{rel}/structured_content.json", json.dumps({"pages": [{"page_idx": 0, "blocks": []}]}))
        zf.writestr(f"{rel}/doc.md", "# hello")
        zf.writestr(f"{rel}/images/a.png", b"\x89PNG\r\n\x1a\n")
        zf.writestr(f"{rel}/source/x.pdf", b"%PDF-1.4 source")
    zip_bytes = buf.getvalue()

    monkeypatch.setattr(ui, "EXTERNAL_RESULTS_DIR", tmp_path / "external_results")
    monkeypatch.setattr(ui, "EXTERNAL_CACHE_FILE", tmp_path / "external_tasks.json")
    monkeypatch.setattr(ui, "EXTERNAL_CACHE", {})
    monkeypatch.setattr(ui, "STATE", {})
    monkeypatch.setattr(ui, "DISMISSED", set())

    async def fake_zip(task_id, dest):
        assert task_id == tid
        dest.write_bytes(zip_bytes)
        return True

    monkeypatch.setattr(ui, "_download_external_zip_to_file", fake_zip)
    task = {
        "task_id": tid,
        "filename": "x.pdf",
        "status": "completed",
        "result_path": f"/app/output/{rel}",
        "origin": "api",
        "size": 10,
    }
    assert asyncio.run(ui._cache_external_task(task)) is True
    meta = ui.EXTERNAL_CACHE[tid]
    assert meta["result_cached"] is True
    assert meta["cached_rel"] == rel
    assert meta["source_available"] is True
    assert (tmp_path / "external_results" / tid / rel / "structured_content.json").is_file()
    assert (tmp_path / "external_results" / tid / rel / "source" / "x.pdf").is_file()

    class FakeResp:
        status_code = 200

        def json(self):
            return []

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, *a, **kw):
            return FakeResp()

    monkeypatch.setattr(ui.httpx, "AsyncClient", FakeClient)
    tasks = asyncio.run(ui.list_tasks())["tasks"]
    assert [t["task_id"] for t in tasks] == [tid]
    assert tasks[0]["result_cached"] is True
    assert tasks[0]["source_available"] is True

    client = TestClient(ui.app)
    assert client.get(f"/api/task/{tid}").json()["result_path"].endswith(rel)
    r = client.get(f"/api/task/{tid}/asset", params={"path": "structured_content.json"})
    assert r.status_code == 200 and r.json()["pages"]
    r = client.get(f"/api/task/{tid}/markdown")
    assert r.status_code == 200 and r.json()["md_content"] == "# hello"
    r = client.get(f"/api/task/{tid}/download")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/zip")
    r = client.get(f"/api/task/{tid}/source")
    assert r.status_code == 200 and r.content == b"%PDF-1.4 source"
    assert r.headers["content-type"] == "application/pdf"
    r = client.get(f"/api/task/{tid}/asset", params={"path": "../evil.json"})
    assert r.status_code == 400

    # 删除/清除外部任务时同时移除本地缓存目录
    r = client.delete(f"/api/task/{tid}")
    assert r.status_code == 200
    assert tid not in ui.EXTERNAL_CACHE
    assert not (tmp_path / "external_results" / tid).exists()


def test_batch_download_rejects_invalid_external_ids():
    from fastapi.testclient import TestClient
    import mineru_ui.app as ui

    client = TestClient(ui.app)
    r = client.get("/api/download", params={"task_ids": "../../etc/passwd"})
    assert r.status_code == 400


def test_external_cache_ttl_prune_removes_old_entries(monkeypatch, tmp_path):
    import time
    import mineru_ui.app as ui

    monkeypatch.setattr(ui, "EXTERNAL_RESULTS_DIR", tmp_path / "external_results")
    monkeypatch.setattr(ui, "EXTERNAL_CACHE_FILE", tmp_path / "external_tasks.json")
    monkeypatch.setattr(ui, "EXTERNAL_CACHE_TTL_DAYS", 30)
    old_tid = "11111111-1111-4111-8111-111111111111"
    new_tid = "22222222-2222-4222-8222-222222222222"
    (tmp_path / "external_results" / old_tid).mkdir(parents=True)
    (tmp_path / "external_results" / new_tid).mkdir(parents=True)
    now = time.time()
    monkeypatch.setattr(ui, "EXTERNAL_CACHE", {
        old_tid: {"task_id": old_tid, "cached_at": now - 31 * 86400},
        new_tid: {"task_id": new_tid, "cached_at": now - 86400},
    })
    removed = ui._prune_external_cache(now=now)
    assert removed == 1
    assert old_tid not in ui.EXTERNAL_CACHE and new_tid in ui.EXTERNAL_CACHE
    assert not (tmp_path / "external_results" / old_tid).exists()


def test_extract_zip_rejects_symlink_entries(monkeypatch, tmp_path):
    import io, stat, zipfile
    import mineru_ui.app as ui
    monkeypatch.setattr(ui, "EXTERNAL_ZIP_MAX_BYTES", 1024 * 1024)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        info = zipfile.ZipInfo("rel/source/evil.pdf")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(info, "/etc/passwd")
    dest = tmp_path / "x"
    dest.mkdir()
    assert ui._extract_zip_safely(buf.getvalue(), dest) is False


def test_source_file_in_root_rejects_symlink_outside(tmp_path):
    import mineru_ui.app as ui
    root = tmp_path / "cache" / "rel"
    (root / "source").mkdir(parents=True)
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"%PDF-outside")
    link = root / "source" / "evil.pdf"
    link.symlink_to(outside)
    assert ui._source_file_in_root(root) is None
    real = root / "source" / "ok.pdf"
    real.write_bytes(b"%PDF-ok")
    found = ui._source_file_in_root(root)
    assert found is not None and found == real.resolve()


def test_external_cache_stops_on_disk_reserve_and_actual_bytes(monkeypatch, tmp_path):
    import io, zipfile
    import mineru_ui.app as ui

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("rel/a.bin", b"x" * 5000)
    dest = tmp_path / "dest"
    dest.mkdir()
    monkeypatch.setattr(ui, "_disk_free_bytes", lambda p: 0)
    monkeypatch.setattr(ui, "EXTERNAL_CACHE_MIN_FREE_BYTES", 1)
    assert ui._extract_zip_safely(buf.getvalue(), dest) is False
    monkeypatch.setattr(ui, "_disk_free_bytes", lambda p: 10**12)
    monkeypatch.setattr(ui, "EXTERNAL_ZIP_MAX_BYTES", 1000)
    assert ui._extract_zip_safely(buf.getvalue(), dest) is False


def test_center_mode_auth_and_pagination(monkeypatch):
    import asyncio
    import mineru_ui.app as ui

    monkeypatch.setattr(ui, "CENTER_MODE", True)
    monkeypatch.setattr(ui, "ASTER_API_KEY", "test-key-123")
    monkeypatch.setattr(ui, "MINERU_API", "https://center.example/ocr/mineru")
    seen_headers = []
    seen_calls = []

    class Resp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, *a, **kw):
            seen_headers.append(dict(kw.get("headers") or {}))

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params=None, timeout=None, **kw):
            seen_calls.append((url, dict(params or {})))
            offset = int((params or {}).get("offset", 0))
            all_tasks = [
                {"object_id": "obj_" + "a" * 32, "task_id": "obj_" + "a" * 32,
                 "local_id": "l1", "status": "queued", "created_at": 1.0},
                {"object_id": "obj_" + "b" * 32, "task_id": "obj_" + "b" * 32,
                 "local_id": "l2", "status": "completed", "created_at": 2.0},
                {"object_id": "obj_" + "c" * 32, "task_id": "obj_" + "c" * 32,
                 "local_id": "l3", "status": "failed", "created_at": 3.0},
            ]
            page = all_tasks[offset: offset + 2]
            return Resp(200, {"ok": True, "tasks": page, "total": 3, "limit": 2, "offset": offset})

    monkeypatch.setattr(ui.httpx, "AsyncClient", FakeClient)
    client = ui._client()
    assert seen_headers[-1].get("X-Api-Key") == "test-key-123"
    tasks = asyncio.run(ui._fetch_center_task_list(client))
    assert [t["local_id"] for t in tasks] == ["l1", "l2", "l3"]
    assert seen_calls[0][1] == {"limit": ui.CENTER_PAGE_LIMIT, "offset": 0}
    assert seen_calls[1][1] == {"limit": ui.CENTER_PAGE_LIMIT, "offset": 2}


def test_center_cache_local_and_external_and_serve(monkeypatch, tmp_path):
    import asyncio
    import io
    import json
    import zipfile
    import mineru_ui.app as ui
    from fastapi.testclient import TestClient

    gid_local = "obj_" + "1" * 32
    gid_ext = "obj_" + "2" * 32
    zip_local = "obj_" + "3" * 32
    zip_ext = "obj_" + "4" * 32
    rel = f"file_parse_{'d' * 32}/doc/vlm"

    def make_zip(prefix):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(f"{rel}/structured_content.json", json.dumps({"pages": [{"page_idx": 0, "blocks": []}]}))
            zf.writestr(f"{rel}/doc.md", f"# {prefix}")
            zf.writestr(f"{rel}/images/a.png", b"\x89PNG\r\n\x1a\n")
            zf.writestr(f"{rel}/source/x.pdf", b"%PDF-1.4 source")
        return buf.getvalue()

    monkeypatch.setattr(ui, "CENTER_MODE", True)
    monkeypatch.setattr(ui, "ASTER_API_KEY", "k")
    monkeypatch.setattr(ui, "MINERU_API", "https://center/ocr/mineru")
    monkeypatch.setattr(ui, "EXTERNAL_RESULTS_DIR", tmp_path / "external_results")
    monkeypatch.setattr(ui, "EXTERNAL_CACHE_FILE", tmp_path / "external_tasks.json")
    monkeypatch.setattr(ui, "EXTERNAL_CACHE", {})
    monkeypatch.setattr(ui, "DISMISSED", set())
    monkeypatch.setattr(ui, "_save_external_cache", lambda: None)
    monkeypatch.setattr(ui, "_save_state", lambda: None)
    src = tmp_path / "local.pdf"
    src.write_bytes(b"%PDF-1.4 local")
    monkeypatch.setattr(ui, "STATE", {
        "local-1": {"id": "local-1", "filename": "local.pdf", "size": 12,
                    "source": str(src), "created_at": 10.0, "phase": "submitted",
                    "upstream_id": gid_local},
    })

    async def fake_download(tid, dest):
        dest.write_bytes(make_zip("local" if tid == gid_local else "ext"))
        return True

    monkeypatch.setattr(ui, "_download_external_zip_to_file", fake_download)

    async def fake_list(_client):
        return [
            {"object_id": gid_local, "task_id": gid_local, "local_id": "L1",
             "status": "completed", "created_at": 10.0},
            {"object_id": gid_ext, "task_id": gid_ext, "local_id": "L2",
             "status": "completed", "created_at": 20.0},
        ]

    async def fake_detail(_client, tid):
        if tid == gid_local:
            return {"task_id": tid, "filename": "local.pdf", "size": 12, "status": "completed",
                    "result_path": f"./output/{rel}",
                    "_center": {"task_object_id": gid_local, "zip_object_id": zip_local}}
        return {"task_id": tid, "filename": "ext.pdf", "size": 99, "status": "completed",
                "result_path": f"./output/{rel}",
                "_center": {"task_object_id": tid, "zip_object_id": zip_ext}}

    monkeypatch.setattr(ui, "_fetch_center_task_list", fake_list)
    monkeypatch.setattr(ui, "_fetch_center_detail", fake_detail)

    asyncio.run(ui._center_cache_once(None))
    assert ui._ZIP_OBJECT_IDS[gid_local] == zip_local
    assert ui._ZIP_OBJECT_IDS[gid_ext] == zip_ext
    assert gid_local in ui.EXTERNAL_CACHE and gid_ext in ui.EXTERNAL_CACHE
    assert ui.EXTERNAL_CACHE[gid_local]["external"] is False
    assert ui.EXTERNAL_CACHE[gid_ext]["external"] is True
    assert (tmp_path / "external_results" / gid_ext / rel / "source" / "x.pdf").is_file()

    class Resp:
        def __init__(self, payload):
            self.status_code = 200
            self._payload = payload

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params=None, **kw):
            if url.endswith("/api/tasks"):
                return Resp({"ok": True, "total": 2, "limit": 200, "offset": 0,
                             "tasks": [
                                 {"object_id": gid_local, "task_id": gid_local, "local_id": "L1", "status": "completed"},
                                 {"object_id": gid_ext, "task_id": gid_ext, "local_id": "L2", "status": "completed"},
                             ]})
            return Resp({})

    monkeypatch.setattr(ui.httpx, "AsyncClient", FakeClient)
    client = TestClient(ui.app)
    tasks = client.get("/api/tasks").json()["tasks"]
    by_id = {t["task_id"]: t for t in tasks}
    assert "local-1" in by_id and gid_ext in by_id
    assert by_id["local-1"]["result_cached"] is True
    assert by_id[gid_ext]["result_cached"] is True
    assert by_id[gid_ext]["source_available"] is True

    # 本机任务容器停后仍从 08 本地缓存提供预览/源文件/下载
    r = client.get("/api/task/local-1/markdown")
    assert r.status_code == 200 and r.json()["md_content"] == "# local"
    r = client.get("/api/task/local-1/asset", params={"path": "structured_content.json"})
    assert r.status_code == 200 and r.json()["pages"]
    r = client.get("/api/task/local-1/source")
    assert r.status_code == 200 and r.content == b"%PDF-1.4 local"
    r = client.get("/api/task/local-1/download")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/zip")
    r = client.get(f"/api/task/{gid_ext}/markdown")
    assert r.status_code == 200 and r.json()["md_content"] == "# ext"
    r = client.get(f"/api/task/{gid_ext}/download")
    assert r.status_code == 200


def test_center_submit_skips_unregistered_queue_endpoints(monkeypatch, tmp_path):
    import asyncio
    import mineru_ui.app as ui

    gid = "obj_" + "9" * 32
    zip_id = "obj_" + "8" * 32
    src = tmp_path / "a.pdf"
    src.write_bytes(b"%PDF-1.4")
    monkeypatch.setattr(ui, "CENTER_MODE", True)
    monkeypatch.setattr(ui, "ASTER_API_KEY", "k")
    monkeypatch.setattr(ui, "MINERU_API", "https://center/ocr/mineru")
    monkeypatch.setattr(ui, "STATE", {
        "local-1": {"id": "local-1", "filename": "a.pdf", "size": 8,
                    "source": str(src), "phase": "uploaded", "upstream_id": None},
    })
    monkeypatch.setattr(ui, "_save_state", lambda: None)
    calls = []

    class Resp:
        status_code = 200
        text = ""

        def json(self):
            return {"task_ids": [gid], "zip_ids": [zip_id], "urls": [f"/ocr/mineru/api/task/{gid}"]}

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, *a, **kw):
            calls.append(("GET", url))
            raise AssertionError("中心模式上传不应调用未登记 GET 接口")

        async def post(self, url, *a, **kw):
            calls.append(("POST", url))
            return Resp()

    monkeypatch.setattr(ui.httpx, "AsyncClient", FakeClient)
    asyncio.run(ui._submit_one("local-1"))
    meta = ui.STATE["local-1"]
    assert meta["upstream_id"] == gid
    assert meta["zip_object_id"] == zip_id
    assert ui._ZIP_OBJECT_IDS[gid] == zip_id
    assert [u for _m, u in calls] == ["https://center/ocr/mineru/api/upload_with_progress"]


def test_center_zip_url_and_delete_obj_id(monkeypatch, tmp_path):
    import mineru_ui.app as ui
    from fastapi.testclient import TestClient

    tid = "obj_" + "7" * 32
    zid = "obj_" + "6" * 32
    monkeypatch.setattr(ui, "CENTER_MODE", True)
    monkeypatch.setattr(ui, "MINERU_API", "https://center/ocr/mineru")
    monkeypatch.setattr(ui, "_ZIP_OBJECT_IDS", {tid: zid})
    assert ui._zip_download_url(tid) == f"https://center/ocr/mineru/api/download_zip?object_id={zid}"
    monkeypatch.setattr(ui, "EXTERNAL_RESULTS_DIR", tmp_path / "external_results")
    monkeypatch.setattr(ui, "EXTERNAL_CACHE_FILE", tmp_path / "external_tasks.json")
    monkeypatch.setattr(ui, "EXTERNAL_CACHE", {})
    monkeypatch.setattr(ui, "DISMISSED", set())
    monkeypatch.setattr(ui, "DISMISSED_FILE", tmp_path / "dismissed.json")
    client = TestClient(ui.app)
    r = client.delete(f"/api/task/{tid}")
    assert r.status_code == 200 and tid in ui.DISMISSED
    assert ui._require_upstream(tid) == tid


def test_extract_zip_prefix_rejects_extra_entries_and_dismissed_not_served(monkeypatch, tmp_path):
    import io
    import zipfile
    import mineru_ui.app as ui
    from fastapi.testclient import TestClient

    rel = f"file_parse_{'a' * 32}/doc/vlm"
    ok_buf = io.BytesIO()
    with zipfile.ZipFile(ok_buf, "w") as zf:
        zf.writestr(f"{rel}/doc.md", "# ok")
    dest_ok = tmp_path / "ok"
    dest_ok.mkdir()
    assert ui._extract_zip_safely(ok_buf.getvalue(), dest_ok, allowed_prefix=rel) is True

    bad_buf = io.BytesIO()
    with zipfile.ZipFile(bad_buf, "w") as zf:
        zf.writestr(f"{rel}/doc.md", "# ok")
        zf.writestr("other_task/secret.txt", "leak")
    dest_bad = tmp_path / "bad"
    dest_bad.mkdir()
    assert ui._extract_zip_safely(bad_buf.getvalue(), dest_bad, allowed_prefix=rel) is False

    tid = "obj_" + "5" * 32
    monkeypatch.setattr(ui, "CENTER_MODE", True)
    monkeypatch.setattr(ui, "EXTERNAL_RESULTS_DIR", tmp_path / "external_results")
    monkeypatch.setattr(ui, "EXTERNAL_CACHE_FILE", tmp_path / "external_tasks.json")
    monkeypatch.setattr(ui, "EXTERNAL_CACHE", {})
    monkeypatch.setattr(ui, "DISMISSED", {tid})
    monkeypatch.setattr(ui, "STATE", {})
    monkeypatch.setattr(ui, "DISMISSED_FILE", tmp_path / "dismissed.json")
    # 已隐藏任务即使本地目录残留也不再对外提供
    cached_dir = tmp_path / "external_results" / tid / rel
    cached_dir.mkdir(parents=True)
    (cached_dir / "doc.md").write_text("# hidden", encoding="utf-8")
    ui.EXTERNAL_CACHE[tid] = {"task_id": tid, "cached_rel": rel, "filename": "x.pdf"}
    client = TestClient(ui.app)
    assert client.get(f"/api/task/{tid}").status_code == 404
    assert client.get(f"/api/task/{tid}/markdown").status_code == 404
    assert client.get(f"/api/task/{tid}/download").status_code == 404
    assert client.get(f"/api/task/{tid}/source").status_code == 404


def test_ensure_cache_lock_cleanup_on_unknown(monkeypatch, tmp_path):
    import asyncio
    import mineru_ui.app as ui

    tid = "obj_" + "4" * 32
    monkeypatch.setattr(ui, "CENTER_MODE", True)
    monkeypatch.setattr(ui, "STATE", {})
    monkeypatch.setattr(ui, "DISMISSED", set())
    monkeypatch.setattr(ui, "EXTERNAL_CACHE", {})
    monkeypatch.setattr(ui, "EXTERNAL_RESULTS_DIR", tmp_path / "external_results")
    monkeypatch.setattr(ui, "_CENTER_NEGATIVE_CACHE", {})
    monkeypatch.setattr(ui, "_CACHE_LOCKS", {})

    async def fake_detail(_client, _tid):
        return None

    monkeypatch.setattr(ui, "_fetch_center_detail", fake_detail)
    assert asyncio.run(ui._ensure_cache_for_task(tid)) is None
    assert ui._CACHE_LOCKS == {}
    assert ui._center_negative_hit(tid) is True


def test_ingest_endpoint_auth_and_store(monkeypatch, tmp_path):
    import io
    import json
    import zipfile
    from fastapi.testclient import TestClient
    import mineru_ui.app as ui

    monkeypatch.setattr(ui, "CENTER_MODE", True)
    monkeypatch.setattr(ui, "INGEST_TOKEN", "ingest-secret")
    monkeypatch.setattr(ui, "EXTERNAL_RESULTS_DIR", tmp_path / "external_results")
    monkeypatch.setattr(ui, "EXTERNAL_CACHE_FILE", tmp_path / "external_tasks.json")
    monkeypatch.setattr(ui, "EXTERNAL_CACHE", {})
    monkeypatch.setattr(ui, "DISMISSED", set())
    monkeypatch.setattr(ui, "STATE", {})
    monkeypatch.setattr(ui, "_save_external_cache", lambda: None)

    async def fake_list(_client):
        return []
    monkeypatch.setattr(ui, "_fetch_center_task_list", fake_list)

    tid = "obj_" + "a" * 32
    rel = f"file_parse_{'b' * 32}/doc/vlm"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"{rel}/doc.md", "# ingested")
        zf.writestr(f"{rel}/structured_content.json", json.dumps({"pages": []}))
    meta = {
        "task_id": tid, "local_id": "loc-1", "filename": "x.pdf", "size": 123,
        "status": "completed", "result_path": f"./output/{rel}",
        "result_rel": rel, "upload_time": "2026-12-19T21:00:00",
    }
    client = TestClient(ui.app)
    # 鉴权失败（含完全不带表单/body 的请求，必须在解析 body 前 401）
    r = client.post("/internal/ingest/task")
    assert r.status_code == 401
    r = client.post("/internal/ingest/task", data={"meta": json.dumps(meta)},
                    files={"result": ("r.zip", buf.getvalue(), "application/zip")})
    assert r.status_code == 401
    r = client.post("/internal/ingest/task", headers={"X-Ingest-Token": "wrong"},
                    data={"meta": json.dumps(meta)},
                    files={"result": ("r.zip", buf.getvalue(), "application/zip")})
    assert r.status_code == 401

    r = client.post(
        "/internal/ingest/task",
        headers={"X-Ingest-Token": "ingest-secret"},
        data={"meta": json.dumps(meta)},
        files={
            "result": ("r.zip", buf.getvalue(), "application/zip"),
            "source": ("x.pdf", b"%PDF-1.4 source", "application/pdf"),
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["result_cached"] is True and body["source_available"] is True
    assert tid in ui.EXTERNAL_CACHE and ui.EXTERNAL_CACHE[tid]["ingested"] is True

    tasks = client.get("/api/tasks").json()["tasks"]
    assert any(t["task_id"] == tid and t["filename"] == "x.pdf" and t["result_cached"] for t in tasks)
    r = client.get(f"/api/task/{tid}/markdown")
    assert r.status_code == 200 and r.json()["md_content"] == "# ingested"
    r = client.get(f"/api/task/{tid}/source")
    assert r.status_code == 200 and r.content == b"%PDF-1.4 source"
    r = client.get(f"/api/task/{tid}/download")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/zip")
    # 结果 ZIP 混入其它目录必须拒绝
    bad = io.BytesIO()
    with zipfile.ZipFile(bad, "w") as zf:
        zf.writestr(f"{rel}/doc.md", "# ok")
        zf.writestr("other/secret.txt", "x")
    r = client.post(
        "/internal/ingest/task",
        headers={"X-Ingest-Token": "ingest-secret"},
        data={"meta": json.dumps(meta)},
        files={"result": ("r.zip", bad.getvalue(), "application/zip")},
    )
    assert r.status_code == 400

    # 已隐藏任务：ACK 但不落盘
    hidden = "obj_" + "c" * 32
    ui.DISMISSED.add(hidden)
    meta_hidden = dict(meta, task_id=hidden)
    r = client.post(
        "/internal/ingest/task",
        headers={"X-Ingest-Token": "ingest-secret"},
        data={"meta": json.dumps(meta_hidden)},
        files={"result": ("r.zip", buf.getvalue(), "application/zip")},
    )
    assert r.status_code == 200 and r.json().get("skipped") == "dismissed"
    assert hidden not in ui.EXTERNAL_CACHE

    # 失败任务仅元数据
    failed = "obj_" + "d" * 32
    meta_failed = {"task_id": failed, "filename": "bad.pdf", "status": "failed"}
    r = client.post(
        "/internal/ingest/task",
        headers={"X-Ingest-Token": "ingest-secret"},
        data={"meta": json.dumps(meta_failed)},
    )
    assert r.status_code == 200 and r.json()["result_cached"] is False
    assert failed in ui.EXTERNAL_CACHE


def test_queue_newest_first_and_file_drawer_times():
    """队列最新任务置顶；文件管理展示开始时间与转换耗时（耗时 = 结束 - 开始）。"""
    import os
    import shutil
    import subprocess
    from pathlib import Path

    base = Path(__file__).resolve().parent.parent / "mineru_ui" / "static"
    js = (base / "app.js").read_text(encoding="utf-8")
    css = (base / "style.css").read_text(encoding="utf-8")

    # 队列不再按状态分组置顶，统一按最新时间倒序
    assert "statusRank" not in js
    assert "sortTasksNewestFirst(S.tasks)" in js
    # 文件管理行列出开始时间与转换时间
    assert "开始时间：" in js and "转换时间：" in js
    assert "taskStartTimeText(task)" in js and "taskConversionTimeText(task)" in js
    assert "sortTasksNewestFirst(rows)" in js
    assert ".file-row-times" in css

    node = shutil.which("node")
    if not node:
        pytest.skip("node 不可用，跳过前端时间函数测试")
    start = js.index("function formatDuration")
    end = js.index("function formatSize")
    snippet = js[start:end]
    script = """
const assert = require('assert')
""" + snippet + """
const tasks = [
  { task_id: 'old', created_at: 1700000000 },
  { task_id: 'new', created_at: 1700000100 },
  { task_id: 'ing', upload_time: '2026-12-21T10:05:00', start_time: '2026-12-21T10:05:01' },
  { task_id: 'wait', start_time: '2023-11-14T00:00:00' },
]
assert.deepStrictEqual(sortTasksNewestFirst(tasks).map(t => t.task_id), ['ing', 'new', 'old', 'wait'])
assert.strictEqual(taskStartTimeText({ start_time: '2026-12-21T10:10:21' }), '2026-12-21 10:10:21')
assert.strictEqual(taskStartTimeText({}), '-')
assert.strictEqual(taskConversionTimeText({ start_time: '2026-12-21T10:00:00', end_time: '2026-12-21T10:01:25' }), '1m 25s')
assert.strictEqual(taskConversionTimeText({ processing_time: 0 }), '0s')
assert.strictEqual(taskConversionTimeText({ status: 'processing', start_time: '2026-12-21T10:00:00' }, Date.parse('2026-12-21T10:00:05')), '5s')
assert.strictEqual(taskConversionTimeText({ status: 'uploaded' }), '-')
assert.strictEqual(taskConversionTimeText({ start_time: '2026-12-21T10:00:00' }), '-')
console.log('ok')
"""
    env = dict(os.environ, TZ="Asia/Shanghai")
    res = subprocess.run([node, "-"], input=script, text=True, capture_output=True, env=env)
    assert res.returncode == 0, f"node 执行失败: {res.stderr}"
    assert res.stdout.strip() == "ok"


def test_parse_page_layout_keeps_sidebar_and_moves_upload_right():
    """左栏保留但不放拖拽区/档位；右侧主区域新建解析页含拖拽区与解析档位。"""
    from pathlib import Path

    base = Path(__file__).resolve().parent.parent / "mineru_ui" / "static"
    html = (base / "index.html").read_text(encoding="utf-8")
    js = (base / "app.js").read_text(encoding="utf-8")
    css = (base / "style.css").read_text(encoding="utf-8")

    # 左栏保留品牌/上传按钮/任务队列，但旧拖拽区/档位/状态区移出
    left_start = html.index('<aside class="left-pane">')
    left_end = html.index("</aside>", left_start)
    left_html = html[left_start:left_end]
    assert 'id="uploadToggle"' in left_html
    assert 'id="taskList"' in left_html
    for old_id in ("uploadPanel", "uploadStatus", "tierSelect"):
        assert f'id="{old_id}"' not in left_html, old_id

    # 右侧主区域解析页
    main_start = html.index('<div class="main">')
    parse_start = html.index('id="parsePage"', main_start)
    right_html = html[parse_start:]
    for needed in ("parsePage", "parseDropzone", "parseFileList", "parseSubmit",
                   "parseBack", "tierSelect", "parseChooseBtn"):
        assert f'id="{needed}"' in right_html, needed
    assert "拖拽文件到此处，或点击选择" in right_html
    assert "解析档位" in right_html
    for tier in ("standard", "flash", "basic", "advanced"):
        assert f'value="{tier}"' in right_html
    assert "开始解析" in right_html
    assert "1GB" not in right_html and "≤ 1GB" not in right_html

    # 交互接线
    assert "function openParsePage" in js and "function closeParsePage" in js
    assert "function stageFiles" in js and "function submitStagedFiles" in js
    assert "uploadPanel" not in js and "uploadStatus" not in js
    assert "el.uploadToggle.addEventListener('click', openParsePage)" in js
    assert "/api/upload" in js and "tier" in js
    # 解析页样式
    assert ".parse-grid" in css and ".parse-dropzone" in css and ".parse-settings-card" in css


class _FakeSubmitResp:
    def __init__(self, status_code, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


def _fake_submit_env(monkeypatch, tmp_path, responses):
    """构造 _submit_one 测试环境：假上游顺序返回响应/异常，记录调用与重试调度。"""
    import mineru_ui.app as ui

    src = tmp_path / "a.png"
    src.write_bytes(b"\x89PNG\r\n\x1a\nfloor")
    monkeypatch.setattr(ui, "STATE", {
        "local-1": {
            "id": "local-1", "filename": "a.png", "size": 14,
            "source": str(src), "phase": "uploaded", "upstream_id": None,
            "tier": "standard", "created_at": 100.0,
        },
    })
    monkeypatch.setattr(ui, "_save_state", lambda: None)
    monkeypatch.setattr(ui, "SUBMIT_RETRIES", 3)
    monkeypatch.setattr(ui, "SUBMIT_RETRY_DELAYS_S", (10.0, 20.0, 30.0))
    calls = []
    scheduled = []

    queue = list(responses)

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, *a, **kw):
            calls.append(url)
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

    def fake_schedule(local_id, delay, attempt_no=None):
        scheduled.append((local_id, delay))
        return None

    monkeypatch.setattr(ui.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(ui, "_schedule_submit_retry", fake_schedule)
    return ui, calls, scheduled, _FakeSubmitResp


async def _drive_submit(ui, local_id="local-1"):
    """模拟延迟定时器到期（清除 next_retry_at 后重新入队），直到提交成功/最终失败。"""
    for _ in range(8):
        meta = ui.STATE[local_id]
        if meta["phase"] == "submitting" and meta.get("next_retry_at") is not None:
            meta["next_retry_at"] = None  # 模拟延迟定时器到期并重新入队
        await ui._submit_one(local_id)
        meta = ui.STATE[local_id]
        if meta["phase"] in ("submitted", "error"):
            return meta
        assert meta["phase"] == "submitting"
        assert meta["next_retry_at"] is not None
        assert meta["last_submit_error"]
    raise AssertionError("提交重试未收敛")


def test_submit_retries_503_three_times_with_delays_then_succeeds(monkeypatch, tmp_path):
    import asyncio
    import mineru_ui.app as ui

    ui, calls, scheduled, Resp = _fake_submit_env(monkeypatch, tmp_path, [
        _FakeSubmitResp(503, {"error": "无可用放置候选", "reason": "no_candidate"}, "503"),
        _FakeSubmitResp(503, {"error": "无可用放置候选", "reason": "no_candidate"}, "503"),
        _FakeSubmitResp(503, {"error": "无可用放置候选", "reason": "no_candidate"}, "503"),
        _FakeSubmitResp(200, {"task_ids": ["up-1"], "zip_ids": ["zip-1"]}),
    ])
    meta = asyncio.run(_drive_submit(ui))
    assert len(calls) == 4
    assert scheduled == [("local-1", 10.0), ("local-1", 20.0), ("local-1", 30.0)]
    assert meta["phase"] == "submitted"
    assert meta["upstream_id"] == "up-1"
    assert meta["submit_attempts"] == 4
    assert meta["last_submit_error"] == ""
    assert meta.get("next_retry_at") is None


def test_submit_retry_exhausted_marks_failed_after_three_retries(monkeypatch, tmp_path):
    import asyncio
    import mineru_ui.app as ui

    ui, calls, scheduled, Resp = _fake_submit_env(monkeypatch, tmp_path, [
        _FakeSubmitResp(503, {"reason": "no_candidate"}, "503") for _ in range(4)
    ])
    meta = asyncio.run(_drive_submit(ui))
    assert len(calls) == 4
    assert scheduled == [("local-1", 10.0), ("local-1", 20.0), ("local-1", 30.0)]
    assert meta["phase"] == "error"
    assert meta["error"] == "upstream_rejected"
    assert meta["submit_attempts"] == 4
    assert meta["last_submit_error"] == "upstream_rejected"
    assert meta.get("next_retry_at") is None


def test_submit_does_not_retry_non_retryable_4xx(monkeypatch, tmp_path):
    import asyncio
    import mineru_ui.app as ui

    ui, calls, scheduled, Resp = _fake_submit_env(monkeypatch, tmp_path, [
        _FakeSubmitResp(400, {"detail": "unsupported tier"}, "400"),
    ])
    meta = asyncio.run(_drive_submit(ui))
    assert len(calls) == 1
    assert scheduled == []
    assert meta["phase"] == "error"
    assert meta["error"] == "upstream_rejected"
    assert meta["submit_attempts"] == 1


def test_submit_retries_connect_error_then_succeeds(monkeypatch, tmp_path):
    import asyncio
    import mineru_ui.app as ui

    ui, calls, scheduled, Resp = _fake_submit_env(monkeypatch, tmp_path, [
        ui.httpx.ConnectError("refused"),
        _FakeSubmitResp(200, {"task_ids": ["up-2"], "zip_ids": []}),
    ])
    meta = asyncio.run(_drive_submit(ui))
    assert len(calls) == 2
    assert scheduled == [("local-1", 10.0)]
    assert meta["phase"] == "submitted"
    assert meta["upstream_id"] == "up-2"
    assert meta["submit_attempts"] == 2


def test_submit_invalid_200_not_retried(monkeypatch, tmp_path):
    import asyncio
    import mineru_ui.app as ui

    ui, calls, scheduled, Resp = _fake_submit_env(monkeypatch, tmp_path, [
        _FakeSubmitResp(200, {"task_ids": []}),
    ])
    meta = asyncio.run(_drive_submit(ui))
    assert len(calls) == 1
    assert scheduled == []
    assert meta["phase"] == "error"
    assert meta["error"] == "upstream_invalid_response"
    assert meta["submit_attempts"] == 1


def test_submit_ambiguous_gateway_response_not_retried(monkeypatch, tmp_path):
    import asyncio
    import mineru_ui.app as ui

    for status, payload, text in [
        (502, None, "<html>Bad Gateway</html>"),
        (504, None, "<html>Gateway Timeout</html>"),
        (503, None, "<html>Service Unavailable</html>"),
    ]:
        ui, calls, scheduled, Resp = _fake_submit_env(monkeypatch, tmp_path, [
            _FakeSubmitResp(status, payload, text),
        ])
        meta = asyncio.run(_drive_submit(ui))
        assert len(calls) == 1, status
        assert scheduled == [], status
        assert meta["phase"] == "error", status
        assert meta["error"] == "upstream_ambiguous", status
        assert "upstream_ambiguous" in ui.ERROR_MESSAGES


def test_submit_read_timeout_not_retried(monkeypatch, tmp_path):
    import asyncio
    import mineru_ui.app as ui

    ui, calls, scheduled, Resp = _fake_submit_env(monkeypatch, tmp_path, [
        ui.httpx.ReadTimeout("slow"),
    ])
    meta = asyncio.run(_drive_submit(ui))
    assert len(calls) == 1
    assert scheduled == []
    assert meta["phase"] == "error"
    assert meta["error"] == "upstream_timeout"
    assert "upstream_timeout" in ui.ERROR_MESSAGES


def test_submit_schedules_retry_without_blocking_worker(monkeypatch):
    import asyncio
    import mineru_ui.app as ui

    enqueued = []
    monkeypatch.setattr(ui, "STATE", {
        "local-1": {"id": "local-1", "phase": "submitting", "upstream_id": None, "next_retry_at": 123.0},
    })
    monkeypatch.setattr(ui, "_save_state", lambda: None)
    monkeypatch.setattr(ui, "_enqueue", lambda local_id: enqueued.append(local_id))

    async def fast_sleep(seconds):
        return None

    monkeypatch.setattr(ui, "_submit_retry_sleep", fast_sleep)

    async def run():
        task = ui._schedule_submit_retry("local-1", 0.0)
        assert task is not None
        await asyncio.gather(task)

    asyncio.run(run())
    assert enqueued == ["local-1"]
    assert ui.STATE["local-1"]["next_retry_at"] is None


def test_phase_status_shows_retrying_message():
    from mineru_ui.app import _phase_status

    status, label, hint = _phase_status({
        "phase": "submitting", "submit_attempts": 2, "last_submit_error": "upstream_rejected",
        "next_retry_at": 9999999999.0,
    })
    assert status == "waiting"
    assert label == "等待重试"
    assert "已尝试 2 次" in hint


def test_stale_retry_timer_does_not_requeue_new_attempt(monkeypatch):
    import asyncio
    import mineru_ui.app as ui

    enqueued = []
    monkeypatch.setattr(ui, "STATE", {
        "local-1": {
            "id": "local-1", "phase": "submitting", "upstream_id": None,
            "submit_attempts": 2, "next_retry_at": 9999999999.0,
        },
    })
    monkeypatch.setattr(ui, "_save_state", lambda: None)
    monkeypatch.setattr(ui, "_enqueue", lambda local_id: enqueued.append(local_id))

    async def fast_sleep(seconds):
        return None

    monkeypatch.setattr(ui, "_submit_retry_sleep", fast_sleep)

    async def run():
        stale = ui._schedule_submit_retry("local-1", 0.0, attempt_no=1)
        await asyncio.gather(stale)
        # 结果未知/错误态也不得被旧定时器复活
        ui.STATE["local-1"]["phase"] = "error"
        ui.STATE["local-1"]["next_retry_at"] = 9999999999.0
        ui._schedule_submit_retry("local-1", 0.0, attempt_no=2)
        await asyncio.gather(*list(ui._submit_retry_timers.values()))
        # 新尝试缺少 next_retry_at（已被消费）也不得重复入队
        ui.STATE["local-1"]["phase"] = "submitting"
        ui.STATE["local-1"]["next_retry_at"] = None
        ui._schedule_submit_retry("local-1", 0.0, attempt_no=2)
        await asyncio.gather(*list(ui._submit_retry_timers.values()))

    asyncio.run(run())
    assert enqueued == []


def test_schedule_retry_replaces_pending_timer_for_same_task(monkeypatch):
    import asyncio
    import mineru_ui.app as ui

    monkeypatch.setattr(ui, "STATE", {
        "local-1": {
            "id": "local-1", "phase": "submitting", "upstream_id": None,
            "submit_attempts": 1, "next_retry_at": 9999999999.0,
        },
    })
    monkeypatch.setattr(ui, "_save_state", lambda: None)
    enqueued = []
    monkeypatch.setattr(ui, "_enqueue", lambda local_id: enqueued.append(local_id))

    async def run():
        gate = asyncio.Event()

        async def slow_sleep(seconds):
            await gate.wait()

        monkeypatch.setattr(ui, "_submit_retry_sleep", slow_sleep)
        first = ui._schedule_submit_retry("local-1", 10.0, attempt_no=1)
        await asyncio.sleep(0)
        second = ui._schedule_submit_retry("local-1", 20.0, attempt_no=1)
        await asyncio.sleep(0)
        assert first.cancelled()
        assert not second.done()
        assert ui._submit_retry_timers["local-1"] is second
        ui._cancel_submit_retry("local-1")
        await asyncio.gather(second, return_exceptions=True)

    asyncio.run(run())
    assert enqueued == []


def test_submit_one_ignores_waiting_timer_or_error_phase(monkeypatch, tmp_path):
    import asyncio
    import mineru_ui.app as ui

    ui, calls, scheduled, Resp = _fake_submit_env(monkeypatch, tmp_path, [])
    meta = ui.STATE["local-1"]
    meta["phase"] = "submitting"
    meta["next_retry_at"] = 9999999999.0
    asyncio.run(ui._submit_one("local-1"))
    assert calls == []
    meta["phase"] = "error"
    meta["next_retry_at"] = None
    asyncio.run(ui._submit_one("local-1"))
    assert calls == []


def test_sso_protects_ui_only_and_logout(monkeypatch):
    """yz-login 只保护根 UI 页面；现有 API/静态资源保持匿名可用；登出清 Cookie 并跳 SSO。"""
    from fastapi.testclient import TestClient
    import mineru_ui.app as ui

    monkeypatch.setattr(ui, "YZ_LOGIN_URL", "http://sso.test")
    monkeypatch.setattr(ui, "YZ_APP_ID", "15")
    monkeypatch.setattr(ui, "SESSION_SECRET", "unit-test-secret")
    seen_tickets = []

    async def fake_verify(ticket):
        seen_tickets.append(ticket)
        if ticket == "good":
            return {"ok": True, "id": 7, "username": "alice", "display_name": "爱丽丝", "is_admin": 0}
        return None

    monkeypatch.setattr(ui, "_verify_yz_ticket", fake_verify)
    client = TestClient(ui.app)

    # 未登录访问 UI 根路径 -> 跳 yz-login（app_id 15）
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "http://sso.test/login?from=id:15"
    # 现有 API/健康检查/静态资源不受认证影响
    assert client.get("/health").status_code == 200
    assert client.get("/api/version").status_code == 200
    assert client.get("/static/app.js?v=1031").status_code == 200

    # 无效 ticket -> 回登录页
    r = client.get("/?ticket=bad", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "http://sso.test/login?from=id:15"

    # 有效 ticket -> 验票、写签名 Cookie、回根路径
    r = client.get("/?ticket=good", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/"
    assert "good" in seen_tickets
    assert ui.SESSION_COOKIE in r.cookies
    r = client.get("/")
    assert r.status_code == 200 and "MinerU 工作台" in r.text

    # 当前用户接口返回真实显示名
    me = client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json() == {"ok": True, "username": "alice", "display_name": "爱丽丝", "is_admin": 0}

    # /callback 同样可用，且错误 ticket 回登录页
    r = client.get("/callback?ticket=bad", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "http://sso.test/login?from=id:15"

    # 登出：清本地 Cookie 并跳 yz-login logout（app_id 15）；之后访问根路径重新要求登录
    r = client.get("/logout", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "http://sso.test/logout?from=id:15"
    assert 'max-age=0' in r.headers.get("set-cookie", "").lower() or "expires=" in r.headers.get("set-cookie", "").lower()
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "http://sso.test/login?from=id:15"

    # 篡改 Cookie 无效
    client.cookies.set(ui.SESSION_COOKIE, "tampered.signature")
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "http://sso.test/login?from=id:15"

    # /api/auth/me 无有效 Cookie 返回 401
    client.cookies.clear()
    assert client.get("/api/auth/me").status_code == 401


def test_ui_logout_and_user_wiring():
    from pathlib import Path

    base = Path(__file__).resolve().parent.parent / "mineru_ui" / "static"
    js = (base / "app.js").read_text(encoding="utf-8")
    html = (base / "index.html").read_text(encoding="utf-8")
    assert "待接入后从这里退出" not in js
    assert "window.location.href = '/logout'" in js
    assert "async function loadUser()" in js
    assert "fetch('/api/auth/me'" in js
    assert "loadUser()" in js
    assert "app.js?v=1031" in html and "style.css?v=1031" in html


def test_verify_yz_ticket_binds_app_and_validates_username(monkeypatch):
    """ticket 校验必须带 app_id/app_secret 绑定到本应用，且响应必须有有效 username。"""
    import asyncio
    import mineru_ui.app as ui

    monkeypatch.setattr(ui, "YZ_LOGIN_URL", "http://sso.test")
    monkeypatch.setattr(ui, "YZ_APP_ID", "15")
    monkeypatch.setattr(ui, "YZ_APP_SECRET", "app-15-secret")
    calls = []

    class Resp:
        def __init__(self, payload, status=200):
            self._payload = payload
            self.status_code = status
            self.text = str(payload)

        def json(self):
            return self._payload

    next_resp = {"item": Resp({"ok": True, "username": "alice", "display_name": "Alice"})}

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, *a, **kw):
            calls.append({"url": url, "params": kw.get("params")})
            return next_resp["item"]

    monkeypatch.setattr(ui.httpx, "AsyncClient", FakeClient)

    data = asyncio.run(ui._verify_yz_ticket("ticket-1"))
    assert data and data["username"] == "alice"
    assert calls[0]["url"] == "http://sso.test/api/ticket/verify"
    assert calls[0]["params"] == {"ticket": "ticket-1", "app_id": "15", "app_secret": "app-15-secret"}

    # 缺 username 必须拒绝
    next_resp["item"] = Resp({"ok": True, "username": "", "display_name": "x"})
    assert asyncio.run(ui._verify_yz_ticket("ticket-2")) is None

    # 未配置 YZ_APP_SECRET 时 fail closed，不发起请求
    monkeypatch.setattr(ui, "YZ_APP_SECRET", "")
    before = len(calls)
    assert asyncio.run(ui._verify_yz_ticket("ticket-3")) is None
    assert len(calls) == before


def test_sso_ticket_errors_do_not_leak_secret_and_httpx_logging_quiet(monkeypatch):
    """SSO ticket 校验异常日志/httpx 日志不得输出 app_secret 或查询 URL。"""
    import asyncio
    import logging
    import mineru_ui.app as ui

    assert logging.getLogger("httpx").level >= logging.WARNING
    assert logging.getLogger("httpcore").level >= logging.WARNING
    monkeypatch.setattr(ui, "YZ_LOGIN_URL", "http://sso.test")
    monkeypatch.setattr(ui, "YZ_APP_ID", "15")
    monkeypatch.setattr(ui, "YZ_APP_SECRET", "super-secret-app-key")
    captured = []

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, *a, **kw):
            raise RuntimeError(f"boom url={url} params={kw.get('params')}")

    class CaptureLogger:
        def warning(self, msg, *a, **kw):
            captured.append(str(msg))

        def error(self, msg, *a, **kw):
            captured.append(str(msg))

        def info(self, msg, *a, **kw):
            captured.append(str(msg))

    monkeypatch.setattr(ui.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(ui, "logger", CaptureLogger())
    assert asyncio.run(ui._verify_yz_ticket("ticket-secret")) is None
    joined = "\n".join(captured)
    assert "super-secret-app-key" not in joined
    assert "ticket-secret" not in joined
    assert "boom url" not in joined


def test_center_list_many_local_tasks_does_not_serial_fetch_details(monkeypatch, tmp_path):
    """大量本地任务列表不得逐条串行查询中心详情；详情补全受 CENTER_LIST_DETAIL_MAX 限制。"""
    import asyncio
    import mineru_ui.app as ui
    from fastapi.testclient import TestClient

    monkeypatch.setattr(ui, "CENTER_MODE", True)
    monkeypatch.setattr(ui, "ASTER_API_KEY", "k")
    monkeypatch.setattr(ui, "MINERU_API", "https://center/ocr/mineru")
    monkeypatch.setattr(ui, "EXTERNAL_RESULTS_DIR", tmp_path / "external_results")
    monkeypatch.setattr(ui, "EXTERNAL_CACHE", {})
    monkeypatch.setattr(ui, "DISMISSED", set())
    monkeypatch.setattr(ui, "CENTER_LIST_DETAIL_MAX", 5)
    monkeypatch.setattr(ui, "_CENTER_DETAIL_CACHE", {})
    monkeypatch.setattr(ui, "_CENTER_NEGATIVE_CACHE", {})
    monkeypatch.setattr(ui, "_save_state", lambda: None)

    state = {}
    remote = []
    for i in range(100):
        gid = f"obj_{i:032x}"
        lid = f"local-{i}"
        state[lid] = {
            "id": lid, "filename": f"doc-{i}.pdf", "size": 100 + i,
            "source": str(tmp_path / f"missing-{i}.pdf"), "created_at": 1000.0 + i,
            "phase": "submitted", "upstream_id": gid,
        }
        remote.append({"object_id": gid, "task_id": gid, "status": "completed", "created_at": 1000.0 + i})
    monkeypatch.setattr(ui, "STATE", state)

    async def fake_list(_client):
        return remote

    detail_calls = []

    async def fake_detail(_client, gid):
        detail_calls.append(gid)
        return {"task_id": gid, "filename": "x.pdf", "status": "completed"}

    monkeypatch.setattr(ui, "_fetch_center_task_list", fake_list)
    monkeypatch.setattr(ui, "_fetch_center_detail", fake_detail)

    tasks = TestClient(ui.app).get("/api/tasks").json()["tasks"]
    assert len(tasks) == 100
    assert len(detail_calls) <= 5, f"too many detail calls: {len(detail_calls)}"
    by_id = {t["task_id"]: t for t in tasks}
    assert by_id["local-99"]["filename"] == "doc-99.pdf"
    assert by_id["local-99"]["size"] == 199
    assert by_id["local-99"]["status"] == "completed"
