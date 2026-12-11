"""MINERU_CONTROL_AUTO_LOAD 默认严格模式测试。"""
import pytest
from fastapi import HTTPException

import gradio_app


def test_auto_load_defaults_to_strict(monkeypatch):
    monkeypatch.delenv("MINERU_CONTROL_AUTO_LOAD", raising=False)
    assert gradio_app._control_auto_load_enabled() is False


def test_auto_load_explicit_true(monkeypatch):
    for value in ("1", "true", "YES", "on"):
        monkeypatch.setenv("MINERU_CONTROL_AUTO_LOAD", value)
        assert gradio_app._control_auto_load_enabled() is True


def test_auto_load_false_values(monkeypatch):
    for value in ("0", "false", "no", "off", ""):
        monkeypatch.setenv("MINERU_CONTROL_AUTO_LOAD", value)
        assert gradio_app._control_auto_load_enabled() is False


def test_startup_preload_only_when_auto_load(monkeypatch):
    monkeypatch.setattr(gradio_app, "MINERU_AVAILABLE", True)
    monkeypatch.setattr(gradio_app, "_control_auto_load", False)
    assert gradio_app._should_preload_at_startup() is False

    monkeypatch.setattr(gradio_app, "_control_auto_load", True)
    assert gradio_app._should_preload_at_startup() is True

    monkeypatch.setattr(gradio_app, "MINERU_AVAILABLE", False)
    assert gradio_app._should_preload_at_startup() is False


def test_file_parse_output_dir_restricted(tmp_path, monkeypatch):
    monkeypatch.setattr(gradio_app, "_FILE_PARSE_OUTPUT_ROOT", tmp_path.resolve())
    assert (
        gradio_app._safe_file_parse_output_dir(str(tmp_path / "sub"))
        == (tmp_path / "sub").resolve()
    )
    with pytest.raises(HTTPException):
        gradio_app._safe_file_parse_output_dir("/etc")
