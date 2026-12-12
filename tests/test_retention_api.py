"""生命周期接口的维护令牌校验。"""
from fastapi.testclient import TestClient

import gradio_app


def test_retention_endpoints_require_token(monkeypatch):
    monkeypatch.setenv("MINERU_MAINTENANCE_TOKEN", "test-maint-token")
    client = TestClient(gradio_app.app)
    assert client.get("/api/retention").status_code == 401
    assert client.post("/api/retention", json={"output_days": 30}).status_code == 401
    assert client.post("/api/maintenance/cleanup", params={"dry_run": 1}).status_code == 401
