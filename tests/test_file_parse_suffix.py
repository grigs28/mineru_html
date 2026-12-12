"""/file_parse 临时文件保留原后缀（4.x 靠后缀识别图片/PDF）。"""
from pathlib import Path

from fastapi.testclient import TestClient

import gradio_app


def test_file_parse_preserves_image_suffix(monkeypatch, tmp_path):
    captured = {}

    async def fake_parse_pdf(**kwargs):
        captured["doc_path"] = kwargs["doc_path"]
        return None

    monkeypatch.setattr(gradio_app, "MINERU_AVAILABLE", True)
    monkeypatch.setattr(gradio_app, "parse_pdf", fake_parse_pdf)
    monkeypatch.setattr(gradio_app, "_FILE_PARSE_OUTPUT_ROOT", tmp_path.resolve())

    client = TestClient(gradio_app.app)
    r = client.post(
        "/file_parse",
        files={"files": ("test.png", b"\x89PNG\r\n\x1a\n", "image/png")},
        data={"output_dir": str(tmp_path)},
    )

    assert r.status_code == 200
    doc_path = Path(captured["doc_path"])
    assert tmp_path.resolve() in doc_path.parents
    assert doc_path.parent.name.startswith("file_parse_")
    assert doc_path.suffix == ".png"
    assert doc_path.name.startswith("temp_")
    assert doc_path.name != "temp_test.png"


def test_file_parse_rejects_output_dir_outside_root(monkeypatch, tmp_path):
    import pytest
    from fastapi import HTTPException

    monkeypatch.setattr(gradio_app, "_FILE_PARSE_OUTPUT_ROOT", tmp_path.resolve())
    with pytest.raises(HTTPException):
        gradio_app._safe_file_parse_output_dir("/etc")
    with pytest.raises(HTTPException):
        gradio_app._safe_path_within(tmp_path, "..", "etc")


def test_file_parse_rejects_unknown_parse_method(monkeypatch, tmp_path):
    monkeypatch.setattr(gradio_app, "MINERU_AVAILABLE", True)
    monkeypatch.setattr(gradio_app, "parse_pdf", lambda **kwargs: None)
    monkeypatch.setattr(gradio_app, "_FILE_PARSE_OUTPUT_ROOT", tmp_path.resolve())

    client = TestClient(gradio_app.app)
    r = client.post(
        "/file_parse",
        files={"files": ("test.png", b"\x89PNG\r\n\x1a\n", "image/png")},
        data={"output_dir": str(tmp_path), "parse_method": "../../etc"},
    )
    assert r.status_code == 400


def test_file_parse_zip_uses_result_dir(monkeypatch, tmp_path):
    import io
    import zipfile

    async def fake_parse_pdf(output_dir=None, **kwargs):
        result_dir = Path(output_dir) / "parsed" / "vlm"
        result_dir.mkdir(parents=True, exist_ok=True)
        (result_dir / "parsed_123.md").write_text("# real 4.x\n", encoding="utf-8")
        return (str(result_dir), "parsed_123")

    monkeypatch.setattr(gradio_app, "MINERU_AVAILABLE", True)
    monkeypatch.setattr(gradio_app, "parse_pdf", fake_parse_pdf)
    monkeypatch.setattr(gradio_app, "_FILE_PARSE_OUTPUT_ROOT", tmp_path.resolve())

    client = TestClient(gradio_app.app)
    r = client.post(
        "/file_parse",
        files={"files": ("test.png", b"\x89PNG\r\n\x1a\n", "image/png")},
        data={"output_dir": str(tmp_path), "response_format_zip": "true"},
    )

    assert r.status_code == 200
    zf = zipfile.ZipFile(io.BytesIO(r.content))
    md_names = [n for n in zf.namelist() if n.endswith("test.md")]
    assert md_names, zf.namelist()
    assert "real 4.x" in zf.read(md_names[0]).decode("utf-8")


def test_file_parse_ignores_client_output_dir(monkeypatch, tmp_path):
    captured = {}

    async def fake_parse_pdf(**kwargs):
        captured["output_dir"] = kwargs["output_dir"]
        return None

    monkeypatch.setattr(gradio_app, "MINERU_AVAILABLE", True)
    monkeypatch.setattr(gradio_app, "parse_pdf", fake_parse_pdf)
    monkeypatch.setattr(gradio_app, "_FILE_PARSE_OUTPUT_ROOT", tmp_path.resolve())

    client = TestClient(gradio_app.app)
    r = client.post(
        "/file_parse",
        files={"files": ("test.png", b"\x89PNG\r\n\x1a\n", "image/png")},
        data={"output_dir": "/etc", "parse_method": "auto"},
    )

    assert r.status_code == 200
    out_dir = Path(captured["output_dir"]).resolve()
    assert tmp_path.resolve() in out_dir.parents
    assert out_dir.name.startswith("file_parse_")
