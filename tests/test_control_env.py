"""MINERU_CONTROL_AUTO_LOAD 默认严格模式测试。"""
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
