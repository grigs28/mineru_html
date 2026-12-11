"""图片 base64 读取的路径限制测试。"""
from src.file.handler import replace_image_with_base64


def test_rejects_traversal_reference(tmp_path):
    base = tmp_path / "out"
    base.mkdir()
    (tmp_path / "secret.jpg").write_bytes(b"secret")
    md = "![x](../secret.jpg)"
    assert replace_image_with_base64(md, str(base)) == md


def test_rejects_absolute_reference(tmp_path):
    base = tmp_path / "out"
    base.mkdir()
    absolute = tmp_path / "abs.jpg"
    absolute.write_bytes(b"secret")
    md = f"![x]({absolute})"
    assert replace_image_with_base64(md, str(base)) == md


def test_reads_image_inside_base(tmp_path):
    base = tmp_path / "out"
    images = base / "images"
    images.mkdir(parents=True)
    (images / "a.jpg").write_bytes(b"\xff\xd8\xff")
    out = replace_image_with_base64("![x](images/a.jpg)", str(base))
    assert "data:image/jpeg;base64," in out
