"""parse_pdf 与控制面的接线测试（不加载真实模型）。"""
import asyncio

import src.file.pdf_processor as pdf_processor


class RecordingService:
    def __init__(self, reject=False):
        self.calls = []
        self.reject = reject

    async def before_parse(self):
        self.calls.append("before")
        if self.reject:
            raise RuntimeError("busy")

    async def after_parse(self):
        self.calls.append("after")


def _prepare(monkeypatch, tmp_path, service):
    src = tmp_path / "sample.pdf"
    src.write_bytes(b"%PDF-1.4 test")

    monkeypatch.setattr(pdf_processor, "MINERU_AVAILABLE", True)
    monkeypatch.setattr(pdf_processor, "read_fn", lambda path: b"%PDF-1.4 test")

    async def fake_aio_do_parse(**kwargs):
        return None

    monkeypatch.setattr(pdf_processor, "aio_do_parse", fake_aio_do_parse)
    monkeypatch.setattr(pdf_processor, "prepare_env", _fake_prepare_env)

    from src import control
    monkeypatch.setattr(control, "get_control_service", lambda: service)
    return src


def _fake_prepare_env(output_dir, pdf_file_name, parse_method):
    import os
    md_dir = os.path.join(output_dir, pdf_file_name, parse_method)
    image_dir = os.path.join(md_dir, "images")
    os.makedirs(image_dir, exist_ok=True)
    return image_dir, md_dir


def test_parse_pdf_calls_control_before_and_after(monkeypatch, tmp_path):
    service = RecordingService()
    src = _prepare(monkeypatch, tmp_path, service)

    result = asyncio.run(
        pdf_processor.parse_pdf(
            doc_path=str(src),
            output_dir=str(tmp_path / "out"),
            end_page_id=99999,
            is_ocr=False,
            formula_enable=True,
            table_enable=True,
            language="ch",
            backend="vlm-engine",
            url=None,
        )
    )

    assert result is not None
    assert service.calls == ["before", "after"]


def test_parse_pdf_does_not_call_after_when_control_rejects(monkeypatch, tmp_path):
    service = RecordingService(reject=True)
    src = _prepare(monkeypatch, tmp_path, service)

    result = asyncio.run(
        pdf_processor.parse_pdf(
            doc_path=str(src),
            output_dir=str(tmp_path / "out"),
            end_page_id=99999,
            is_ocr=False,
            formula_enable=True,
            table_enable=True,
            language="ch",
            backend="vlm-engine",
            url=None,
        )
    )

    assert result is None
    assert service.calls == ["before"]


def test_parse_pdf_propagates_control_not_ready(monkeypatch, tmp_path):
    """严格模式下控制面拒绝必须抛 ControlNotReady，不能被吞成 None。"""
    import pytest

    from src.control.service import ControlNotReady

    service = RecordingService(reject=True)

    async def reject_before():
        service.calls.append("before")
        raise ControlNotReady()

    service.before_parse = reject_before
    src = _prepare(monkeypatch, tmp_path, service)

    with pytest.raises(ControlNotReady):
        asyncio.run(
            pdf_processor.parse_pdf(
                doc_path=str(src),
                output_dir=str(tmp_path / "out"),
                end_page_id=99999,
                is_ocr=False,
                formula_enable=True,
                table_enable=True,
                language="ch",
                backend="vlm-engine",
                url=None,
            )
        )

    assert service.calls == ["before"]
