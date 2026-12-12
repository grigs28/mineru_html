"""/file_parse 之外：MINERU_HEADLESS 关闭自带 web 的测试。"""
from fastapi.testclient import TestClient

import gradio_app


def test_headless_flag_parsing(monkeypatch):
    monkeypatch.setenv("MINERU_HEADLESS", "1")
    assert gradio_app._headless_enabled() is True
    monkeypatch.setenv("MINERU_HEADLESS", "off")
    assert gradio_app._headless_enabled() is False
    monkeypatch.delenv("MINERU_HEADLESS", raising=False)
    assert gradio_app._headless_enabled() is False


def test_headless_root_returns_404(monkeypatch):
    monkeypatch.setenv("MINERU_HEADLESS", "1")
    client = TestClient(gradio_app.app)
    r = client.get("/")
    assert r.status_code == 404
    assert r.json() == {"ok": False, "error": "ui_disabled"}
