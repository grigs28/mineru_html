"""MinerU 4.x parse_pdf 适配测试（假 SDK，不安装 MinerU 4）。"""
import asyncio
import os

from src import control
import src.file.pdf_processor as pp


class FakeResult:
    def save(self, writer) -> None:
        os.makedirs(writer.parent_dir, exist_ok=True)
        with open(os.path.join(writer.parent_dir, "markdown.md"), "w", encoding="utf-8") as fh:
            fh.write("# 4.x\n")


class FakeWriter:
    def __init__(self, parent_dir: str):
        self.parent_dir = parent_dir


def test_parse_pdf_444_uses_sdk_and_renames_md(monkeypatch, tmp_path):
    src = tmp_path / "sample.pdf"
    src.write_bytes(b"%PDF-1.4 test")
    calls = {}

    async def fake_parse(path, *, tier, ocr_mode, page_range):
        calls.update(
            path=str(path), tier=tier, ocr_mode=ocr_mode, page_range=page_range
        )
        return FakeResult()

    monkeypatch.setattr(pp, "MINERU4", True)
    monkeypatch.setattr(pp, "MINERU_AVAILABLE", True)
    monkeypatch.setattr(pp, "mineru4_parse_async", fake_parse, raising=False)
    monkeypatch.setattr(pp, "FileBasedDataWriter", FakeWriter, raising=False)
    monkeypatch.setattr(control, "get_control_service", lambda: None)

    result = asyncio.run(
        pp.parse_pdf(
            doc_path=str(src),
            output_dir=str(tmp_path / "out"),
            end_page_id=5,
            is_ocr=True,
            formula_enable=True,
            table_enable=True,
            language="ch",
            backend="vlm-engine",
            url=None,
        )
    )

    assert result is not None
    local_md_dir, file_name = result
    assert calls["tier"] == "standard"
    assert calls["ocr_mode"] == "ocr"
    assert calls["page_range"] == "1-6"
    assert os.path.exists(os.path.join(local_md_dir, f"{file_name}.md"))
    assert not os.path.exists(os.path.join(local_md_dir, "markdown.md"))


def test_parse_pdf_444_negative_end_page_means_all(monkeypatch, tmp_path):
    """-1 等负数页范围按全部页处理，不能拼成 1-0。"""
    src = tmp_path / "sample.pdf"
    src.write_bytes(b"%PDF-1.4 test")
    calls = {}

    async def fake_parse(path, *, tier, ocr_mode, page_range):
        calls["page_range"] = page_range
        return FakeResult()

    monkeypatch.setattr(pp, "MINERU4", True)
    monkeypatch.setattr(pp, "MINERU_AVAILABLE", True)
    monkeypatch.setattr(pp, "mineru4_parse_async", fake_parse, raising=False)
    monkeypatch.setattr(pp, "FileBasedDataWriter", FakeWriter, raising=False)
    monkeypatch.setattr(control, "get_control_service", lambda: None)

    asyncio.run(
        pp.parse_pdf(
            doc_path=str(src),
            output_dir=str(tmp_path / "out"),
            end_page_id=-1,
            is_ocr=False,
            formula_enable=True,
            table_enable=True,
            language="ch",
            backend="vlm-engine",
            url=None,
        )
    )

    assert calls["page_range"] == ""


def test_parse_pdf_fails_closed_when_sdk_import_broken(monkeypatch, tmp_path):
    """MinerU 已安装但 SDK 导入失败时必须抛错，不能空跑返回成功。"""
    monkeypatch.setattr(pp, "MINERU_IMPORT_ERROR", "mineru 4.x SDK 导入失败: boom")

    import pytest

    with pytest.raises(RuntimeError, match="SDK 导入失败"):
        asyncio.run(
            pp.parse_pdf(
                doc_path=str(tmp_path / "x.pdf"),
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


def test_parse_pdf_444_uses_requested_tier(monkeypatch, tmp_path):
    src = tmp_path / "sample.pdf"
    src.write_bytes(b"%PDF-1.4 test")
    calls = {}

    async def fake_parse(path, *, tier, ocr_mode, page_range):
        calls["tier"] = tier
        return FakeResult()

    monkeypatch.setattr(pp, "MINERU4", True)
    monkeypatch.setattr(pp, "MINERU_AVAILABLE", True)
    monkeypatch.setattr(pp, "mineru4_parse_async", fake_parse, raising=False)
    monkeypatch.setattr(pp, "FileBasedDataWriter", FakeWriter, raising=False)
    monkeypatch.setattr(control, "get_control_service", lambda: None)

    asyncio.run(
        pp.parse_pdf(
            doc_path=str(src),
            output_dir=str(tmp_path / "out"),
            end_page_id=99999,
            is_ocr=False,
            formula_enable=True,
            table_enable=True,
            language="ch",
            backend="vlm-engine",
            url=None,
            tier="flash",
        )
    )

    assert calls["tier"] == "flash"
