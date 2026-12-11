"""/file_parse 路径参数安全测试。"""
from fastapi.testclient import TestClient

import gradio_app


def test_file_parse_rejects_unknown_parse_method(monkeypatch, tmp_path):
    monkeypatch.setattr(gradio_app, "MINERU_AVAILABLE", True)
    monkeypatch.setattr(gradio_app, "_FILE_PARSE_OUTPUT_ROOT", tmp_path.resolve())

    client = TestClient(gradio_app.app)
    r = client.post(
        "/file_parse",
        files={"files": ("test.png", b"\x89PNG\r\n\x1a\n", "image/png")},
        data={"output_dir": str(tmp_path), "parse_method": "../../etc"},
    )

    assert r.status_code == 400
