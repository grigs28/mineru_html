"""/file_parse 请求目录回收与日志注入防护测试。"""
from pathlib import Path

from fastapi.testclient import TestClient

import gradio_app
from src.task.models import TaskStatus


def _client(monkeypatch, tmp_path):
    monkeypatch.setattr(gradio_app, "MINERU_AVAILABLE", True)
    monkeypatch.setattr(gradio_app, "parse_pdf", _fake_parse_ok)
    monkeypatch.setattr(gradio_app, "_FILE_PARSE_OUTPUT_ROOT", tmp_path.resolve())
    return TestClient(gradio_app.app)


async def _fake_parse_ok(**kwargs):
    return None


def test_rejected_suffix_does_not_leave_request_dir(monkeypatch, tmp_path):
    """后缀校验失败时不应创建/残留 per-request 目录。"""
    client = _client(monkeypatch, tmp_path)

    r = client.post(
        "/file_parse",
        files={"files": ("payload.exe", b"MZ", "application/octet-stream")},
        data={"output_dir": str(tmp_path)},
    )

    assert r.status_code == 400
    assert list(tmp_path.glob("file_parse_*")) == []


def test_successful_parse_removes_request_dir(monkeypatch, tmp_path):
    """响应构建完成后应删除 per-request 目录，避免长期堆积。"""
    client = _client(monkeypatch, tmp_path)

    r = client.post(
        "/file_parse",
        files={"files": ("test.png", b"\x89PNG\r\n\x1a\n", "image/png")},
        data={"output_dir": str(tmp_path)},
    )

    assert r.status_code == 200
    assert list(tmp_path.glob("file_parse_*")) == []


def test_json_response_removes_request_dir(monkeypatch, tmp_path):
    """JSON 返回模式同样要回收 per-request 目录。"""
    client = _client(monkeypatch, tmp_path)

    r = client.post(
        "/file_parse",
        files={"files": ("test.png", b"\x89PNG\r\n\x1a\n", "image/png")},
        data={"output_dir": str(tmp_path), "response_format_zip": "false"},
    )

    assert r.status_code == 200
    assert list(tmp_path.glob("file_parse_*")) == []


def test_client_output_dir_log_is_sanitized(monkeypatch, tmp_path):
    """客户端 output_dir 不得以原始控制字符写入日志（防日志注入）。"""
    client = _client(monkeypatch, tmp_path)
    messages = []
    sink_id = gradio_app.logger.add(
        lambda m: messages.append(m.record["message"]), level="WARNING"
    )
    try:
        r = client.post(
            "/file_parse",
            files={"files": ("test.png", b"\x89PNG\r\n\x1a\n", "image/png")},
            data={"output_dir": "/etc/\nINFO forged-line", "parse_method": "auto"},
        )
    finally:
        gradio_app.logger.remove(sink_id)

    assert r.status_code == 200
    target = [m for m in messages if "已忽略客户端 output_dir" in m]
    assert len(target) == 1
    assert "\n" not in target[0]
    assert "\\n" in target[0]


class _NoReadUpload:
    """只提供文件名的假上传对象；一旦被读内容就报错。"""

    def __init__(self, name):
        self.filename = name

    def read(self):
        raise AssertionError("校验阶段不应读取上传内容")


def test_upload_validation_uses_filenames_only():
    """校验阶段只读文件名，不把全部上传内容堆在内存里。"""
    paths, bad_suffix = gradio_app._validated_upload_paths(
        [_NoReadUpload("ok.png"), _NoReadUpload("bad.exe")]
    )

    assert paths is None
    assert bad_suffix == ".exe"


def test_upload_validation_returns_paths_for_valid_files():
    paths, bad_suffix = gradio_app._validated_upload_paths(
        [_NoReadUpload("a.png"), _NoReadUpload("b.pdf")]
    )

    assert bad_suffix is None
    assert paths is not None
    assert [p.name for p in paths] == ["a.png", "b.pdf"]


def test_file_parse_returns_503_when_control_rejects(monkeypatch, tmp_path):
    """严格让卡下控制面拒绝时，/file_parse 必须返回明确错误而不是假成功。"""
    from src.control.service import ControlNotReady

    async def reject(**kwargs):
        raise ControlNotReady()

    monkeypatch.setattr(gradio_app, "MINERU_AVAILABLE", True)
    monkeypatch.setattr(gradio_app, "parse_pdf", reject)
    monkeypatch.setattr(gradio_app, "_FILE_PARSE_OUTPUT_ROOT", tmp_path.resolve())

    client = TestClient(gradio_app.app)
    r = client.post(
        "/file_parse",
        files={"files": ("test.png", b"\x89PNG\r\n\x1a\n", "image/png")},
        data={"output_dir": str(tmp_path)},
    )

    assert r.status_code == 503
    assert r.json() == {"ok": False, "error": "control_unloaded"}
    assert list(tmp_path.glob("file_parse_*")) == []


def test_file_parse_registers_api_tasks_in_task_list(monkeypatch, tmp_path):
    """通过 /file_parse 直接调用的 API 请求也要出现在任务列表里。"""
    from fastapi.testclient import TestClient
    import gradio_app

    async def fake_parse_pdf(**kwargs):
        out = Path(kwargs["output_dir"]) / "doc" / "vlm"
        out.mkdir(parents=True, exist_ok=True)
        (out / "doc.md").write_text("# hello", encoding="utf-8")
        return str(out), "doc_1"

    monkeypatch.setattr(gradio_app, "MINERU_AVAILABLE", True)
    monkeypatch.setattr(gradio_app, "parse_pdf", fake_parse_pdf)
    monkeypatch.setattr(gradio_app, "_FILE_PARSE_OUTPUT_ROOT", tmp_path.resolve())
    before = set(gradio_app.task_manager.tasks)
    try:
        client = TestClient(gradio_app.app)
        r = client.post(
            "/file_parse",
            files=[
                ("files", ("api-a.pdf", b"%PDF-1.4", "application/pdf")),
                ("files", ("api-b.pdf", b"%PDF-1.4", "application/pdf")),
            ],
            data={"output_dir": "./output"},
        )
        assert r.status_code == 200
        new_tasks = {
            tid: t for tid, t in gradio_app.task_manager.tasks.items() if tid not in before
        }
        assert len(new_tasks) == 2
        assert sorted(t.filename for t in new_tasks.values()) == ["api-a.pdf", "api-b.pdf"]
        assert all(t.origin == "api" and t.status == TaskStatus.COMPLETED for t in new_tasks.values())
        assert all(t.size == len(b"%PDF-1.4") for t in new_tasks.values())
    finally:
        for tid in set(gradio_app.task_manager.tasks) - before:
            gradio_app.task_manager.tasks.pop(tid, None)


def test_file_parse_failure_marks_task_failed(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    import gradio_app

    async def fake_parse_pdf(**kwargs):
        return None

    monkeypatch.setattr(gradio_app, "MINERU_AVAILABLE", True)
    monkeypatch.setattr(gradio_app, "parse_pdf", fake_parse_pdf)
    monkeypatch.setattr(gradio_app, "_FILE_PARSE_OUTPUT_ROOT", tmp_path.resolve())
    before = set(gradio_app.task_manager.tasks)
    try:
        client = TestClient(gradio_app.app)
        r = client.post(
            "/file_parse",
            files={"files": ("bad.pdf", b"%PDF-1.4", "application/pdf")},
            data={"output_dir": "./output"},
        )
        assert r.status_code == 200
        new_tasks = [t for tid, t in gradio_app.task_manager.tasks.items() if tid not in before]
        assert len(new_tasks) == 1
        assert new_tasks[0].origin == "api"
        assert new_tasks[0].status == TaskStatus.FAILED
    finally:
        for tid in set(gradio_app.task_manager.tasks) - before:
            gradio_app.task_manager.tasks.pop(tid, None)


def test_file_parse_progress_callback_ignored_after_terminal(monkeypatch, tmp_path):
    """解析完成后的迟到进度回调不能把任务状态改回处理中。"""
    from fastapi.testclient import TestClient
    import asyncio
    import gradio_app

    captured = {}

    async def fake_parse_pdf(**kwargs):
        captured["cb"] = kwargs.get("progress_callback")
        out = Path(kwargs["output_dir"]) / "doc" / "vlm"
        out.mkdir(parents=True, exist_ok=True)
        (out / "doc.md").write_text("# hello", encoding="utf-8")
        return str(out), "doc_1"

    monkeypatch.setattr(gradio_app, "MINERU_AVAILABLE", True)
    monkeypatch.setattr(gradio_app, "parse_pdf", fake_parse_pdf)
    monkeypatch.setattr(gradio_app, "_FILE_PARSE_OUTPUT_ROOT", tmp_path.resolve())
    before = set(gradio_app.task_manager.tasks)
    try:
        client = TestClient(gradio_app.app)
        r = client.post(
            "/file_parse",
            files={"files": ("late.pdf", b"%PDF-1.4", "application/pdf")},
            data={"output_dir": "./output"},
        )
        assert r.status_code == 200
        created = [t for tid, t in gradio_app.task_manager.tasks.items() if tid not in before]
        assert created and created[0].status == TaskStatus.COMPLETED
        asyncio.run(captured["cb"](50, "late progress"))
        assert created[0].status == TaskStatus.COMPLETED
        assert created[0].progress == 100
    finally:
        for tid in set(gradio_app.task_manager.tasks) - before:
            gradio_app.task_manager.tasks.pop(tid, None)


def test_file_parse_keeps_result_dir_for_task_and_zip_lookup(monkeypatch, tmp_path):
    """外部 API /file_parse 任务要保留结果目录并可从 task_id 下载，供 08 缓存。"""
    import gradio_app

    async def fake_parse_pdf(**kwargs):
        out = Path(kwargs["output_dir"]) / "doc" / "vlm"
        out.mkdir(parents=True, exist_ok=True)
        (out / "doc.md").write_text("# hello", encoding="utf-8")
        return str(out), "doc_1"

    monkeypatch.setattr(gradio_app, "MINERU_AVAILABLE", True)
    monkeypatch.setattr(gradio_app, "parse_pdf", fake_parse_pdf)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gradio_app, "_FILE_PARSE_OUTPUT_ROOT", (tmp_path / "output").resolve())
    monkeypatch.setattr(gradio_app, "load_server_file_list", lambda: [])
    before = set(gradio_app.task_manager.tasks)
    try:
        client = TestClient(gradio_app.app)
        r = client.post(
            "/file_parse",
            files={"files": ("keep.pdf", b"%PDF-1.4", "application/pdf")},
            data={"output_dir": "./output"},
        )
        assert r.status_code == 200
        new_tasks = [t for tid, t in gradio_app.task_manager.tasks.items() if tid not in before]
        assert len(new_tasks) == 1
        task = new_tasks[0]
        assert task.status == TaskStatus.COMPLETED
        assert task.result_path and Path(task.result_path).is_dir()
        src_file = Path(task.result_path) / "source" / "keep.pdf"
        assert src_file.read_bytes() == b"%PDF-1.4"
        assert list((tmp_path / "output").glob("file_parse_*")), "成功结果目录应保留"
        # download_zip 能按 task_id（经 task.result_path）定位 file_parse 目录
        r2 = client.get("/api/download_zip", params={"task_id": task.task_id})
        assert r2.status_code == 200
        assert r2.headers["content-type"].startswith("application/zip")
        # /file_parse 同步返回的 ZIP 也必须包含 source/
        import io, zipfile
        with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
            names = zf.namelist()
            src_entries = [n for n in names if "/source/" in n]
            assert src_entries, names
            assert zf.read(src_entries[0]) == b"%PDF-1.4"
    finally:
        for tid in set(gradio_app.task_manager.tasks) - before:
            gradio_app.task_manager.tasks.pop(tid, None)


def test_persist_task_source_sanitizes_name_and_stays_in_source_dir(tmp_path):
    from src.file.handler import persist_task_source

    result_dir = tmp_path / "res"
    assert persist_task_source(str(result_dir), "../../evil.pdf", content=b"data") is True
    saved = result_dir / "source" / "evil.pdf"
    assert saved.read_bytes() == b"data"
    assert list(result_dir.rglob("*.pdf")) == [saved]
    # 连续点号/隐藏文件也必须保留 .pdf 后缀，08 才识别为源文件
    for idx, name in enumerate(("a..pdf", "...pdf", ".hidden.pdf")):
        target = tmp_path / f"res2-{idx}"
        assert persist_task_source(str(target), name, content=b"x") is True
        files = list((target / "source").iterdir())
        assert len(files) == 1 and files[0].suffix == ".pdf", (name, files)


def test_persist_task_source_rejects_symlink_source_dir(tmp_path):
    from src.file.handler import persist_task_source

    result_dir = tmp_path / "res"
    result_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (result_dir / "source").symlink_to(outside)
    assert persist_task_source(str(result_dir), "a.pdf", content=b"x") is False
    assert not (outside / "a.pdf").exists()


def test_upload_with_progress_reuse_is_scoped_to_placement(monkeypatch, tmp_path):
    """不同 placement 不能复用同名未完成 upload 任务（防跨租户对象归属混淆）。"""
    from fastapi.testclient import TestClient
    import gradio_app

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gradio_app.task_manager, "add_to_queue", lambda tid: None)
    before = set(gradio_app.task_manager.tasks)
    try:
        client = TestClient(gradio_app.app)
        r1 = client.post(
            "/api/upload_with_progress",
            files={"files": ("same.pdf", b"%PDF-1.4 a", "application/pdf")},
            headers={"X-Mineru-Placement-Id": "plc_A"},
        )
        r2 = client.post(
            "/api/upload_with_progress",
            files={"files": ("same.pdf", b"%PDF-1.4 b", "application/pdf")},
            headers={"X-Mineru-Placement-Id": "plc_B"},
        )
        assert r1.status_code == 200 and r2.status_code == 200
        id1 = r1.json()["task_ids"][0]
        id2 = r2.json()["task_ids"][0]
        assert id1 != id2
        # 同 placement 才允许复用
        r3 = client.post(
            "/api/upload_with_progress",
            files={"files": ("same.pdf", b"%PDF-1.4 c", "application/pdf")},
            headers={"X-Mineru-Placement-Id": "plc_A"},
        )
        assert r3.status_code == 200 and r3.json()["task_ids"][0] == id1
    finally:
        for tid in set(gradio_app.task_manager.tasks) - before:
            gradio_app.task_manager.tasks.pop(tid, None)


def test_download_zip_requires_explicit_selector(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)
    assert client.get("/api/download_zip").status_code == 400
    assert client.get("/api/download_zip", params={"object_id": "anything"}).status_code == 400
