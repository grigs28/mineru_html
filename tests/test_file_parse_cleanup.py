"""/file_parse 请求目录回收与日志注入防护测试。"""
from pathlib import Path

from fastapi.testclient import TestClient

import gradio_app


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
