# Copyright (c) Opendatalab. All rights reserved.

import os
import re
import base64
import shutil
from pathlib import Path
from typing import Tuple
from urllib.parse import unquote

from loguru import logger


def decode_filename(filename: str) -> str:
    """兼容外部调用方把文件名 URL 编码后上传（%XX 形态）。

    编码形态每个汉字膨胀为 9 字节（晋 → %E6%99%8B），长中文名落盘会超
    Linux 文件名 255 字节上限报 Errno 36。检测到 %XX 序列时解码还原，
    未编码的名字原样返回。
    """
    if filename and re.search(r'%[0-9A-Fa-f]{2}', filename):
        decoded = unquote(filename)
        return decoded or filename
    return filename or ''


def sanitize_filename(filename: str) -> str:
    """格式化压缩文件的文件名"""
    sanitized = re.sub(r'[/\\\.]{2,}|[/\\]', '', filename)
    sanitized = re.sub(r'[^\w.-]', '_', sanitized, flags=re.UNICODE)
    if sanitized.startswith('.'):
        sanitized = '_' + sanitized[1:]
    return sanitized or 'unnamed'


def image_to_base64(image_path: str) -> str:
    """将图片文件转换为base64编码"""
    try:
        with open(image_path, 'rb') as image_file:
            return base64.b64encode(image_file.read()).decode('utf-8')
    except Exception as e:
        logger.error(f"转换图片为base64失败: {e}")
        return ""


def replace_image_with_base64(markdown_text: str, image_dir_path: str) -> str:
    """将Markdown中的图片路径替换为base64编码。

    只允许读取 image_dir_path 目录内的普通文件；绝对路径或 ../ 穿越直接保留原文，
    防止恶意 Markdown 把本机文件读进 API 响应。
    """
    # 匹配Markdown中的图片标签
    pattern = r'\!\[(?:[^\]]*)\]\(([^)]+)\)'
    base = Path(image_dir_path).resolve()

    def replace(match):
        relative_path = match.group(1)
        candidate = (base / relative_path).resolve()
        try:
            candidate.relative_to(base)
        except ValueError:
            return match.group(0)
        if candidate.is_file():
            base64_image = image_to_base64(str(candidate))
            # 保持原始的alt文本，只替换URL部分
            return match.group(0).replace(f'({relative_path})', f'(data:image/jpeg;base64,{base64_image})')
        # 如果图片文件不存在，返回原始链接
        return match.group(0)

    # 应用替换
    return re.sub(pattern, replace, markdown_text)


def cleanup_file(file_path: str) -> None:
    """清理临时文件"""
    try:
        if os.path.exists(file_path):
            os.remove(file_path)
    except Exception as e:
        logger.warning(f"清理文件失败 {file_path}: {e}")


async def load_task_markdown_content(filename: str, result_path: str) -> Tuple[str, str]:
    """加载任务的Markdown内容"""
    try:
        if not result_path or not os.path.exists(result_path):
            return "", ""
        
        # 查找Markdown文件
        md_files = []
        for root, dirs, files in os.walk(result_path):
            for file in files:
                if file.endswith('.md'):
                    md_files.append(os.path.join(root, file))
        
        if not md_files:
            logger.warning(f"No markdown files found in: {result_path}")
            return "", ""
        
        # 使用第一个找到的Markdown文件
        md_path = md_files[0]
        logger.info(f"Loading markdown file: {md_path}")
        
        with open(md_path, 'r', encoding='utf-8') as f:
            txt_content = f.read()
        
        # 转换图片为base64
        md_content = replace_image_with_base64(txt_content, result_path)
        
        logger.info(f"Successfully loaded markdown content, length: {len(md_content)}")
        return md_content, txt_content
        
    except Exception as e:
        logger.error(f"加载Markdown内容失败: {e}")
        return "", ""


def safe_stem(file_path):
    """安全地获取文件名的stem部分"""
    stem = Path(file_path).stem
    # 只保留字母、数字、下划线、点和中文字符，其他字符替换为下划线
    return re.sub(r'[^\w.\u4e00-\u9fff]', '_', stem)


def persist_task_source(result_dir: str, filename: str | None, *, source_path: str | None = None, content: bytes | None = None) -> bool:
    """把任务源文件保存到结果目录的 source/ 子目录（随结果 ZIP 提供给 08 缓存）。"""
    if not result_dir:
        return False
    raw_name = Path(filename or "source").name
    suffix_match = re.search(r"(\.[A-Za-z0-9]{1,12})$", raw_name)
    suffix = suffix_match.group(1).lower() if suffix_match else ""
    stem = raw_name[: -len(suffix)] if suffix else raw_name
    safe_stem = sanitize_filename(stem)
    if safe_stem == "unnamed":
        safe_stem = "source"
    safe = f"{safe_stem}{suffix}"
    try:
        result_root = Path(result_dir).resolve()
        source_dir = result_root / "source"
        if source_dir.is_symlink():
            return False
        source_dir.mkdir(parents=True, exist_ok=True)
        if source_dir.is_symlink():
            return False
        src_root = source_dir.resolve()
        src_root.relative_to(result_root)
        target = (src_root / safe).resolve()
        target.relative_to(src_root)
        if target.is_symlink():
            return False
        if content is not None:
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(target, flags, 0o644)
            with os.fdopen(fd, "wb") as fh:
                fh.write(content)
        elif source_path:
            shutil.copy2(source_path, target)
        else:
            return False
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"保存任务源文件失败: {type(exc).__name__}")
        return False
