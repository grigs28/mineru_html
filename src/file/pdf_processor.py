# Copyright (c) Opendatalab. All rights reserved.

import os
import time
import asyncio
from pathlib import Path

from loguru import logger

from src.control import ControlNotReady

# 尝试导入 MinerU；4.x 走 mineru.parser SDK，3.4.5 走 cli.common
MINERU4 = False
MINERU_AVAILABLE = False
MINERU_IMPORT_ERROR = None

try:
    import mineru.version as _mineru_version_mod

    _MINERU_INSTALLED_MAJOR = int(str(_mineru_version_mod.__version__).split(".", 1)[0])
except Exception:
    _MINERU_INSTALLED_MAJOR = 0


def _read_bytes(path):
    if not isinstance(path, Path):
        path = Path(path)
    with open(str(path), "rb") as input_file:
        return input_file.read()


try:
    from mineru.parser import parse_async as mineru4_parse_async
    from mineru.parser.writer import FileBasedDataWriter
    MINERU4 = True
    MINERU_AVAILABLE = True
    read_fn = _read_bytes
except ImportError as _mineru4_import_error:
    MINERU4 = False
    if _MINERU_INSTALLED_MAJOR >= 4:
        # 4.x 已安装但 SDK 导入失败：4.x 没有 cli.common，回退只会空跑并伪装成功。
        # 标记 fail closed，由 parse_pdf 抛错让调用方看到明确失败。
        MINERU_IMPORT_ERROR = (
            f"mineru {_MINERU_INSTALLED_MAJOR}.x SDK 导入失败: {_mineru4_import_error}"
        )
    else:
        try:
            from mineru.cli.common import prepare_env, read_fn, aio_do_parse
            MINERU_AVAILABLE = True
        except ImportError:
            # 如果MinerU模块不可用，创建简单的替代函数
            MINERU_AVAILABLE = False

            def prepare_env(output_dir, pdf_file_name, parse_method):
                local_md_dir = str(os.path.join(output_dir, pdf_file_name, parse_method))
                local_image_dir = os.path.join(str(local_md_dir), "images")
                os.makedirs(local_image_dir, exist_ok=True)
                os.makedirs(local_md_dir, exist_ok=True)
                return local_image_dir, local_md_dir

            read_fn = _read_bytes

            async def aio_do_parse(*args, **kwargs):
                # 简化版本，不进行实际处理
                pass


def to_pdf(file_path):
    """将文件转换为PDF格式"""
    if file_path is None:
        return None

    pdf_bytes = read_fn(file_path)
    from src.file.handler import safe_stem
    unique_filename = f'{safe_stem(file_path)}.pdf'
    
    # 构建完整的文件路径
    tmp_file_path = os.path.join(os.path.dirname(file_path), unique_filename)
    
    # 将字节数据写入文件
    with open(tmp_file_path, 'wb') as tmp_pdf_file:
        tmp_pdf_file.write(pdf_bytes)
    
    return tmp_file_path


async def _parse_pdf_444(doc_path, output_dir, end_page_id, is_ocr, progress_callback=None, tier=None):
    """MinerU 4.x：parse_async + ParseResult.save，保持原有输出目录/文件名约定。"""
    from src.file.handler import safe_stem

    file_name = f'{safe_stem(Path(doc_path).stem)}_{time.strftime("%y%m%d_%H%M%S")}'
    local_md_dir = os.path.join(output_dir, file_name, "vlm")
    os.makedirs(local_md_dir, exist_ok=True)

    page_range = ""
    if (
        Path(doc_path).suffix.lower() == ".pdf"
        and end_page_id is not None
        and 0 <= int(end_page_id) < 99999
    ):
        page_range = f"1-{int(end_page_id) + 1}"
    tier = (tier or os.getenv("MINERU_TIER", "standard")).strip().lower()
    if tier not in {"flash", "basic", "standard", "advanced"}:
        tier = "standard"

    async def progress_simulator():
        progress = 20
        while progress <= 90:
            await asyncio.sleep(2)
            progress += 2
            if progress_callback and progress <= 90:
                await progress_callback(progress, f"正在处理PDF内容... ({progress}%)")

    progress_task = asyncio.create_task(progress_simulator()) if progress_callback else None
    try:
        result = await mineru4_parse_async(
            doc_path,
            tier=tier,
            ocr_mode="ocr" if is_ocr else "auto",
            page_range=page_range,
        )
        writer = FileBasedDataWriter(local_md_dir)
        # ParseResult.save 会写 markdown.md / middle_json.json / structured_content.json + 素材
        await asyncio.to_thread(result.save, writer)
        legacy_md = os.path.join(local_md_dir, "markdown.md")
        target_md = os.path.join(local_md_dir, f"{file_name}.md")
        if os.path.exists(legacy_md):
            os.replace(legacy_md, target_md)
        elif not os.path.exists(target_md):
            logger.warning(f"4.x 未生成 Markdown 文件: {local_md_dir}")
        if progress_callback:
            await progress_callback(95, "PDF解析完成，生成输出文件")
        return local_md_dir, file_name
    finally:
        if progress_task is not None:
            progress_task.cancel()
            try:
                await progress_task
            except asyncio.CancelledError:
                pass


async def parse_pdf(doc_path, output_dir, end_page_id, is_ocr, formula_enable, table_enable, language, backend, url, tier=None, progress_callback=None):
    """解析PDF文件，采用与sample文件相同的转换方法"""
    if MINERU_IMPORT_ERROR:
        # MinerU 已安装但 SDK 导入失败：明确失败，绝不空跑返回“成功”
        raise RuntimeError(MINERU_IMPORT_ERROR)

    os.makedirs(output_dir, exist_ok=True)

    # OCR 控制面（Aster）：计数在途请求 + 按需唤醒/加载模型。
    # 只有真实 MinerU 环境才接入；降级模式不涉及引擎。
    control_service = None
    control_active = False
    if MINERU_AVAILABLE:
        try:
            from src.control import get_control_service

            control_service = get_control_service()
            if control_service is not None:
                await control_service.before_parse()
                control_active = True
        except ControlNotReady:
            # 严格让卡：控制面拒绝必须让调用方看到明确失败，不能吞成 None
            raise
        except Exception as e:
            logger.error(f"OCR 控制面拒绝解析: {e}")
            return None

    try:
        if MINERU4:
            return await _parse_pdf_444(
                doc_path, output_dir, end_page_id, is_ocr, progress_callback, tier=tier
            )

        from src.file.handler import safe_stem
        file_name = f'{safe_stem(Path(doc_path).stem)}_{time.strftime("%y%m%d_%H%M%S")}'
        pdf_data = read_fn(doc_path)
        if is_ocr:
            parse_method = 'ocr'
        else:
            parse_method = 'auto'

        # 无论外部传入什么 backend，固定使用 vlm-engine
        # （v0.7.1 向后兼容：已有 API 调用可能传 pipeline/vlm-sglang-engine 等，
        #  内部统一走 VLM 引擎，传入值仅作兼容、不影响实际引擎）
        backend = "vlm-engine"
        parse_method = "vlm"

        local_image_dir, local_md_dir = prepare_env(output_dir, file_name, parse_method)
        
        # 不在这里设置固定进度，让模拟器从20%开始平滑推进
        
        # 启动进度模拟器
        async def progress_simulator():
            """模拟进度更新，让用户看到处理正在进行"""
            progress = 20
            while progress <= 90:  # 从20%模拟到90%
                await asyncio.sleep(2)  # 每2秒更新一次
                progress += 2
                if progress_callback and progress <= 90:  # 确保不超过90%
                    await progress_callback(progress, f"正在处理PDF内容... ({progress}%)")
        
        # 同时运行处理任务和进度模拟器
        if progress_callback:
            # 创建进度模拟任务
            progress_task = asyncio.create_task(progress_simulator())
            
            # 运行实际处理任务
            parse_task = asyncio.create_task(aio_do_parse(
                output_dir=output_dir,
                pdf_file_names=[file_name],
                pdf_bytes_list=[pdf_data],
                p_lang_list=[language],
                parse_method=parse_method,
                end_page_id=end_page_id,
                formula_enable=formula_enable,
                table_enable=table_enable,
                backend=backend,
                server_url=url,
            ))
            
            # 等待处理完成；无论成功/异常都回收进度模拟器，避免任务泄漏
            try:
                await parse_task
            finally:
                progress_task.cancel()
                try:
                    await progress_task
                except asyncio.CancelledError:
                    pass
        else:
            # 如果没有进度回调，直接运行处理
            await aio_do_parse(
                output_dir=output_dir,
                pdf_file_names=[file_name],
                pdf_bytes_list=[pdf_data],
                p_lang_list=[language],
                parse_method=parse_method,
                end_page_id=end_page_id,
                formula_enable=formula_enable,
                table_enable=table_enable,
                backend=backend,
                server_url=url,
            )
        
        # 更新进度：处理完成
        if progress_callback:
            await progress_callback(95, "PDF解析完成，生成输出文件")
        
        return local_md_dir, file_name
    except Exception as e:
        logger.exception(e)
        return None
    finally:
        if control_active and control_service is not None:
            await control_service.after_parse()
