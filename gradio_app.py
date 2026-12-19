# Copyright (c) Opendatalab. All rights reserved.

import base64
import os
import re
import shutil
import time
import zipfile
import glob
import uuid
import asyncio
import json
import gc
import threading
import tempfile
from pathlib import Path
from contextlib import asynccontextmanager
from datetime import datetime
from enum import Enum
from typing import Dict, Any

import click
import uvicorn
from fastapi import FastAPI, UploadFile, File, Form, Header, HTTPException, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask
from typing import List, Optional
from loguru import logger

# 添加当前目录到Python路径
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# 导入自定义模块
from src.task.models import TaskStatus, QueueStatus, TaskInfo
from src.task.manager import TaskManager
from src.task.processor import process_tasks_background
from src.file.manager import load_server_file_list, save_server_file_list
from src.file.handler import sanitize_filename, image_to_base64, replace_image_with_base64, cleanup_file, load_task_markdown_content, safe_stem, decode_filename, persist_task_source
from src.file.pdf_processor import parse_pdf, to_pdf
from src.utils.vram import cleanup_vram, check_vram_available
from src.utils.helpers import _ensure_output_dir
from src.control import ControlNotReady, ControlService, set_control_service
from src.control.app import start_control_server, start_control_monitor
from src.control.mineru_backend import create_mineru_backend

# 尝试导入 MinerU；兼容 3.4.5 与 4.x
MINERU_MAJOR = 0
MINERU_AVAILABLE = False


def _read_bytes(path):
    if not isinstance(path, Path):
        path = Path(path)
    with open(str(path), "rb") as input_file:
        return input_file.read()


def _short_sha256(text):
    import hashlib
    return hashlib.sha256(text.encode()).hexdigest()[:16]


try:
    import mineru.version as _mineru_version_mod
    MINERU_MAJOR = int(str(_mineru_version_mod.__version__).split(".", 1)[0])
except Exception:
    MINERU_MAJOR = 0

if MINERU_MAJOR >= 4:
    try:
        from mineru.filetypes import PDF_EXTENSIONS, IMAGE_EXTENSIONS
        from mineru.utils.cli_parser import arg_parse
        pdf_suffixes = sorted(PDF_EXTENSIONS)
        image_suffixes = sorted(IMAGE_EXTENSIONS)
        read_fn = _read_bytes
        str_sha256 = _short_sha256
        MINERU_AVAILABLE = True
    except ImportError:
        MINERU_AVAILABLE = False
else:
    try:
        from mineru.cli.common import pdf_suffixes, image_suffixes, read_fn
        from mineru.utils.cli_parser import arg_parse
        from mineru.utils.hash_utils import str_sha256
        MINERU_AVAILABLE = True
    except ImportError:
        MINERU_AVAILABLE = False

if not MINERU_AVAILABLE:
    # 如果MinerU模块不可用，创建简单的替代函数
    pdf_suffixes = ["pdf"]
    image_suffixes = ["png", "jpeg", "jpg", "webp", "gif"]
    read_fn = _read_bytes
    str_sha256 = _short_sha256

    def arg_parse(ctx):
        return {}


# 创建任务管理器实例
task_manager = TaskManager()

# OCR 控制面（Aster）：业务口 7860/5555 不变，控制口 7861 只由本机 Agent 调用。
# 初始状态由 main() 预加载后更新；直接 uvicorn 启动时第一个请求会触发加载。
def _control_auto_load_enabled() -> bool:
    """只有显式 1/true/yes/on 才开启自动加载；缺省严格让卡。

    Phase 2 由 Aster 网关拿到租约后调 /control/load；未配置时不能让业务请求绕过租约。
    """
    return os.getenv("MINERU_CONTROL_AUTO_LOAD", "0").strip().lower() in {
        "1", "true", "yes", "on"
    }


_control_auto_load = _control_auto_load_enabled()
control_service = ControlService(
    backend=create_mineru_backend(),
    waiting_provider=task_manager.count_waiting,
    initial_state="unloaded" if MINERU_AVAILABLE else "error",
    auto_load=_control_auto_load,
)
if _control_auto_load:
    logger.warning(
        "MINERU_CONTROL_AUTO_LOAD 已启用：无租约的业务请求会自动加载模型，"
        "绕过 Aster 网关租约；仅限阶段一/调试，生产应保持 0"
    )


def _should_preload_at_startup() -> bool:
    """只有显式 auto-load 才在启动时预加载；严格模式等 /control/load。"""
    return bool(MINERU_AVAILABLE and _control_auto_load)


set_control_service(control_service)


class _MainLoopHolder:
    loop = None


_main_loop_holder = _MainLoopHolder()


async def _run_on_main_loop(coro):
    """控制线程把 load/unload 调度到主事件循环执行。"""
    loop = _main_loop_holder.loop
    if loop is None or loop.is_closed():
        coro.close()
        raise RuntimeError("main event loop not ready")
    future = asyncio.run_coroutine_threadsafe(coro, loop)
    # 给主循环操作留上限：load 最长 180s，避免控制线程无限挂住
    return await asyncio.to_thread(future.result, 190)


_RETENTION_BASE = os.getenv("MINERU_RETENTION_DIR", "./config")
_RETENTION_INTERVAL_S = int(os.getenv("MINERU_RETENTION_INTERVAL_S", "86400"))


async def _retention_loop():
    """每小时按保留策略清理结果、失败源文件与任务记录。"""
    from src.retention import run_cleanup

    await asyncio.sleep(60)
    while True:
        try:
            await asyncio.to_thread(run_cleanup, "./output", task_manager, _RETENTION_BASE, False)
        except Exception as exc:
            logger.warning(f"生命周期清理失败: {exc}")
        await asyncio.sleep(_RETENTION_INTERVAL_S)


@asynccontextmanager
async def _lifespan(_app):
    """启动回环控制口与显存监控；缺令牌时控制口不启动（fail closed）。"""
    _main_loop_holder.loop = asyncio.get_running_loop()
    token = os.getenv("MINERU_CONTROL_TOKEN", "").strip()
    start_control_server(control_service, token=token, runner=_run_on_main_loop)
    start_control_monitor(control_service, control_service.backend)
    retention_task = asyncio.create_task(_retention_loop())
    try:
        yield
    finally:
        retention_task.cancel()
        try:
            await retention_task
        except asyncio.CancelledError:
            pass


# 创建FastAPI应用
def _project_version() -> str:
    """项目版本（单一来源：CHANGELOG.md 首条 ## [x.y.z]）。"""
    try:
        _p = os.path.join(os.path.dirname(__file__), "CHANGELOG.md")
        if os.path.exists(_p):
            with open(_p, "r", encoding="utf-8") as _f:
                _m = re.search(r"^## \[(.*?)\]", _f.read(), flags=re.MULTILINE)
                if _m and _m.group(1):
                    return _m.group(1)
    except Exception:
        pass
    return "0.0.0"


def _headless_enabled() -> bool:
    """MINERU_HEADLESS=1 时不提供自带 web（UI 在 08），只保留 API 与控制面。"""
    return os.getenv("MINERU_HEADLESS", "").strip().lower() in {"1", "true", "yes", "on"}

app = FastAPI(title="MinerU Web Interface", version=_project_version(), lifespan=_lifespan)
app.add_middleware(GZipMiddleware, minimum_size=1000)

# 获取静态文件目录路径
static_dir = os.path.join(os.path.dirname(__file__), "static")
if not os.path.exists(static_dir):
    os.makedirs(static_dir, exist_ok=True)

# 挂载静态文件（headless 模式只保留 API，不提供自带 web）
if not _headless_enabled():
    app.mount("/static", StaticFiles(directory=static_dir), name="static")



@app.get("/api/backend_options")
async def get_backend_options():
    """获取可用的后端选项"""
    try:
        sglang_engine_enable = getattr(app.state, 'sglang_engine_enable', False)
        
        # 固定只保留 vlm-engine（vllm）后端
        backend_options = [
            {"value": "vlm-engine", "label": "VLM Engine"}
        ]
        default_backend = "vlm-engine"
        
        return JSONResponse(content={
            "backend_options": backend_options,
            "default_backend": default_backend
        })
    except Exception as e:
        logger.exception(e)
        return JSONResponse(
            status_code=500,
            content={"error": f"获取后端选项失败: {str(e)}"}
        )

@app.get("/CHANGELOG.md")
async def get_changelog():
    """获取CHANGELOG.md文件内容"""
    try:
        changelog_path = os.path.join(os.path.dirname(__file__), "CHANGELOG.md")
        if os.path.exists(changelog_path):
            with open(changelog_path, "r", encoding="utf-8") as f:
                content = f.read()
            return HTMLResponse(content=content, media_type="text/plain; charset=utf-8")
        else:
            return JSONResponse(
                status_code=404,
                content={"error": "CHANGELOG.md文件未找到"}
            )
    except Exception as e:
        logger.exception(e)
        return JSONResponse(
            status_code=500,
            content={"error": f"读取CHANGELOG失败: {str(e)}"}
        )

@app.get("/api/version")
async def get_version():
    """返回项目版本号（CHANGELOG.md 首条）+ MinerU 引擎版本。"""
    try:
        version = f"v{_project_version()}"
        # 读取 MinerU 引擎版本（标识底层 VLM 引擎版本）
        mineru_version = None
        if MINERU_AVAILABLE:
            try:
                from mineru.version import __version__ as _mineru_ver
                mineru_version = str(_mineru_ver)
            except Exception:
                mineru_version = None
        return JSONResponse(content={"version": version, "mineru_version": mineru_version})
    except Exception as e:
        logger.exception(e)
        return JSONResponse(status_code=500, content={"error": f"读取版本失败: {str(e)}"})

@app.get("/api/file_list")
async def api_get_file_list():
    """获取服务器端共享的文件列表（用于多PC共享）。"""
    try:
        # 从file_list.json获取文件列表
        file_list = load_server_file_list()
        
        # 同时从任务管理器获取任务状态，确保一致性
        task_dict = {task.task_id: task for task in task_manager.tasks.values()}
        
        # 更新file_list中的状态与任务管理器保持一致
        for file_info in file_list:
            task_id = file_info.get("taskId")
            if task_id and task_id in task_dict:
                task = task_dict[task_id]
                # 同步任务状态到file_list
                file_info["status"] = task.status.value
                file_info["progress"] = task.progress
                file_info["message"] = task.message
                file_info["startTime"] = task.start_time.isoformat() if task.start_time else file_info.get("startTime")
                file_info["endTime"] = task.end_time.isoformat() if task.end_time else file_info.get("endTime")
                file_info["errorMessage"] = task.error_message
                file_info["result_path"] = task.result_path
                
                # 计算处理时间
                if task.start_time and task.end_time:
                    duration = (task.end_time - task.start_time).total_seconds()
                    file_info["processingTime"] = duration
                elif "startTime" in file_info and "endTime" in file_info and file_info["startTime"] and file_info["endTime"]:
                    start_time = datetime.fromisoformat(file_info["startTime"].replace('Z', '+00:00'))
                    end_time = datetime.fromisoformat(file_info["endTime"].replace('Z', '+00:00'))
                    duration = (end_time - start_time).total_seconds()
                    file_info["processingTime"] = duration
                else:
                    file_info["processingTime"] = None
        
        # 确保任务管理器中的任务也在file_list中（避免因file_list.json文件丢失导致任务信息丢失）
        for task in task_manager.tasks.values():
            # 检查是否已存在于file_list中
            existing = False
            for file_info in file_list:
                if file_info.get("taskId") == task.task_id:
                    existing = True
                    break
            
            if not existing:
                # 如果任务管理器中有但file_list中没有，则添加进去
                # v0.9.5: 优先用任务记录的 size（上传时已写入），否则 stat 磁盘原件
                upload_path = os.path.join("./output", f"{task.task_id}_{task.filename}")
                file_size = task.size or (os.path.getsize(upload_path) if os.path.exists(upload_path) else 0)
                file_info = {
                    "name": task.filename,
                    "size": file_size,
                    "origin": task.origin,
                    "status": task.status.value,
                    "uploadTime": task.upload_time.isoformat() if task.upload_time else None,
                    "startTime": task.start_time.isoformat() if task.start_time else None,
                    "endTime": task.end_time.isoformat() if task.end_time else None,
                    "processingTime": None,
                    "taskId": task.task_id,
                    "progress": task.progress,
                    "message": task.message,
                    "errorMessage": task.error_message,
                    "outputDir": task.result_path or None  # 添加输出目录字段
                }
                
                # 计算处理时间
                if task.start_time and task.end_time:
                    duration = (task.end_time - task.start_time).total_seconds()
                    file_info["processingTime"] = duration
                
                file_list.append(file_info)
        
        # 按上传时间排序（最新的在前）
        file_list.sort(key=lambda x: x.get("uploadTime") or "", reverse=True)

        # 回填文件大小（v0.9.5）：size 为 0 的条目依次尝试
        # ① ./output/{taskId}_{name} 上传原件（仅转换完成前存在）
        # ② 结果目录里的 *_origin.pdf（转换完成后原件被删，用 dumped 原件兜底，历史条目也受益）
        for file_info in file_list:
            if file_info.get("size"):
                continue
            task_id = file_info.get("taskId")
            name = file_info.get("name")
            if task_id and name:
                upload_path = os.path.join("./output", f"{task_id}_{name}")
                if os.path.exists(upload_path):
                    file_info["size"] = os.path.getsize(upload_path)
                    continue
            result_dir = file_info.get("outputDir") or file_info.get("result_path")
            if result_dir and os.path.isdir(result_dir):
                origins = glob.glob(os.path.join(result_dir, "**", "*_origin.pdf"), recursive=True)
                if origins:
                    file_info["size"] = os.path.getsize(origins[0])

        return JSONResponse(content=file_list)
    except Exception as e:
        logger.exception(e)
        return JSONResponse(status_code=500, content={"error": f"获取文件列表失败: {str(e)}"})

@app.post("/api/file_list")
async def api_set_file_list(payload: dict):
    """设置（合并）服务器端文件列表。payload: {"files": [...]}"""
    try:
        files = payload.get("files", [])
        if not isinstance(files, list):
            return JSONResponse(status_code=400, content={"error": "files必须是数组"})
        
        # 读取当前服务器文件列表
        current_file_list = load_server_file_list()
        
        # 创建当前文件列表的taskId到索引的映射
        current_task_ids = {}
        for i, file_info in enumerate(current_file_list):
            taskId = file_info.get("taskId")
            if taskId:
                current_task_ids[taskId] = i
        
        # 合并文件列表：新文件添加，已有taskId的文件更新
        for new_file in files:
            new_taskId = new_file.get("taskId")
            if new_taskId and new_taskId in current_task_ids:
                # 如果taskId存在，更新现有条目
                idx = current_task_ids[new_taskId]
                # 保留原始的size信息，更新其他字段
                original_size = current_file_list[idx].get("size", 0)
                new_file["size"] = original_size
                current_file_list[idx] = new_file
            else:
                # 如果taskId不存在，添加新条目
                current_file_list.append(new_file)
        
        # 保存合并后的文件列表
        save_server_file_list(current_file_list)
        return JSONResponse(content={"ok": True})
    except Exception as e:
        logger.exception(e)
        return JSONResponse(status_code=500, content={"error": f"保存文件列表失败: {str(e)}"})

@app.post("/api/remove_file")
async def api_remove_file(request: dict):
    """删除单个文件"""
    try:
        filename = request.get("filename")
        if not filename:
            return JSONResponse(status_code=400, content={"error": "缺少文件名"})
        
        # 从文件列表中获取taskId并删除记录
        current_file_list = load_server_file_list()
        task_to_remove = None
        updated_file_list = []
        
        for f in current_file_list:
            if f.get("name") == filename:
                task_to_remove = f.get("taskId")
                logger.info(f"找到要删除的文件: {filename}, taskId: {task_to_remove}")
            else:
                updated_file_list.append(f)
        
        # 删除对应的输出目录
        if task_to_remove:
            output_dir = "./output"
            if os.path.exists(output_dir):
                for dir_name in os.listdir(output_dir):
                    if dir_name.startswith(task_to_remove.replace('-', '_')):
                        dir_path = os.path.join(output_dir, dir_name)
                        if os.path.isdir(dir_path):
                            import shutil
                            shutil.rmtree(dir_path)
                            logger.info(f"已删除输出目录: {dir_path}")
        
        # 从任务管理器中删除对应的任务（如果存在）
        if task_to_remove and task_to_remove in task_manager.tasks:
            del task_manager.tasks[task_to_remove]
            # 任务已删除，无需保存到文件
            logger.info(f"已从任务管理器中删除任务: {task_to_remove}")
        
        # 保存更新后的文件列表
        save_server_file_list(updated_file_list)
        
        logger.info(f"文件 {filename} 已从列表、任务和输出目录中删除")
        return JSONResponse(content={"ok": True, "message": f"文件 {filename} 已删除"})
    except Exception as e:
        logger.exception(e)
        return JSONResponse(status_code=500, content={"error": f"删除文件失败: {str(e)}"})

@app.post("/api/clear_all")
async def api_clear_all():
    """清空所有任务和文件列表"""
    try:
        # 清空任务管理器（v0.9.6: 走 stop_queue 重置工人标志，
        # 否则工人退出后 _workers_started 残留 True，队列空转不再处理）
        task_manager.stop_queue()
        task_manager.tasks.clear()
        # 任务和队列状态已重置，无需保存到文件
        
        # 清空服务器文件列表
        save_server_file_list([])
        
        logger.info("所有任务和文件列表已清空")
        return JSONResponse(content={"ok": True, "message": "所有任务已清空"})
    except Exception as e:
        logger.exception(e)
        return JSONResponse(status_code=500, content={"error": f"清空失败: {str(e)}"})

@app.get("/", response_class=HTMLResponse)
async def read_root(request: Request, ticket: str = ""):
    """返回主页面（v0.9.1 起需 yz-login 登录；API 端点不受影响）

    v0.9.3: yz-login 按注册的应用 URL 跳回根路径（/?ticket=xxx），
    根路径也要处理 ticket，转发给回调逻辑验票。
    """
    if _headless_enabled():
        # 生产：UI 在 08，本服务只作 API 引擎
        return JSONResponse(status_code=404, content={"ok": False, "error": "ui_disabled"})
    from src.auth import verify_session_cookie, login_redirect_url, SESSION_COOKIE
    if ticket:
        return await yz_login_callback(ticket)
    if not verify_session_cookie(request.cookies.get(SESSION_COOKIE, "")):
        return RedirectResponse(url=login_redirect_url(), status_code=302)
    html_path = os.path.join(static_dir, "index.html")
    if os.path.exists(html_path):
        with open(html_path, "r", encoding="utf-8") as f:
            return HTMLResponse(content=f.read())
    else:
        # 返回错误页面
        return HTMLResponse(content="""
<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>MinerU PDF转换工具</title>
</head>
<body>
            <h1>MinerU PDF转换工具</h1>
    <p>静态文件未找到，请检查static/index.html文件是否存在。</p>
</body>
</html>
        """)

# ==================== yz-login 统一登录（v0.9.1，只保护 UI 页面，API 全放行） ====================

@app.get("/callback")
async def yz_login_callback(ticket: str = ""):
    """yz-login 登录成功回调：验票 → 签发会话 Cookie → 回首页"""
    from src.auth import verify_ticket, make_session_cookie, login_redirect_url, SESSION_COOKIE
    if not ticket:
        return RedirectResponse(url=login_redirect_url(), status_code=302)
    user = await verify_ticket(ticket)
    if not user:
        logger.warning("yz-login 回调验票失败，重定向回登录页")
        return RedirectResponse(url=login_redirect_url(), status_code=302)
    resp = RedirectResponse(url="/", status_code=302)
    resp.set_cookie(SESSION_COOKIE, make_session_cookie(user),
                    max_age=12 * 3600, httponly=True, samesite="lax")
    logger.info(f"用户登录成功: {user.get('display_name')}({user.get('username')})")
    return resp


@app.get("/logout")
async def yz_logout():
    """登出：清本地会话 Cookie → yz-login 登出页"""
    from src.auth import logout_redirect_url, SESSION_COOKIE
    resp = RedirectResponse(url=logout_redirect_url(), status_code=302)
    resp.delete_cookie(SESSION_COOKIE)
    return resp


@app.get("/api/auth/me")
async def auth_me(request: Request):
    """当前登录用户信息（前端 header 显示用）"""
    from src.auth import verify_session_cookie, SESSION_COOKIE
    user = verify_session_cookie(request.cookies.get(SESSION_COOKIE, ""))
    if not user:
        return JSONResponse(status_code=401, content={"ok": False})
    return JSONResponse(content={"ok": True, "username": user.get("u"),
                                 "display_name": user.get("d"), "is_admin": user.get("admin", 0)})


_FILE_PARSE_OUTPUT_ROOT = Path(
    os.getenv("MINERU_FILE_PARSE_OUTPUT_ROOT", "./output")
).resolve()


def _safe_file_parse_output_dir(requested: str) -> Path:
    """限制 /file_parse 只能写入配置根目录内，防止任意路径写入。"""
    root = _FILE_PARSE_OUTPUT_ROOT
    candidate = Path(requested or root).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        raise HTTPException(status_code=400, detail="output_dir 不在允许目录内")
    return candidate


def _new_file_parse_output_dir() -> Path:
    """为每次 /file_parse 创建独立服务端子目录，忽略客户端 output_dir。"""
    root = _FILE_PARSE_OUTPUT_ROOT
    root.mkdir(parents=True, exist_ok=True)
    request_dir = root / f"file_parse_{uuid.uuid4().hex}"
    request_dir.mkdir(parents=True, exist_ok=False)
    return request_dir


def _safe_log_value(value: object, limit: int = 200) -> str:
    """客户端可控值转成单行 repr，避免换行/控制字符注入日志。"""
    return repr(str(value)[:limit])


def _validated_upload_paths(files) -> tuple[Optional[List[Path]], Optional[str]]:
    """只按文件名校验后缀，不读取上传内容；返回 (路径列表, 非法后缀)。"""
    paths = []
    for file in files:
        # 外部调用方可能 URL 编码文件名（%XX 形态会撑爆 255 字节落盘上限），先还原
        file.filename = decode_filename(file.filename or "")
        file_path = Path(file.filename)
        suffix = file_path.suffix.lower()
        if suffix.lstrip(".") not in pdf_suffixes + image_suffixes:
            return None, suffix
        paths.append(file_path)
    return paths, None


def _safe_path_within(root: Path, *parts: str) -> Path:
    """拼接后再次确认路径仍在 root 内。"""
    root = root.resolve()
    candidate = root.joinpath(*parts).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        raise HTTPException(status_code=400, detail="路径越界")
    return candidate


def _path_within_root(path: str, root: Path) -> bool:
    """只读判断 path 是否在 root 内。"""
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except (ValueError, OSError):
        return False


@app.post("/file_parse")
async def parse_files(
    files: List[UploadFile] = File(...),
    output_dir: str = Form("./output"),
    lang_list: List[str] = Form(["ch"]),
    backend: str = Form("vlm-engine"),
    parse_method: str = Form("auto"),
    formula_enable: bool = Form(True),
    table_enable: bool = Form(True),
    server_url: Optional[str] = Form(None),
    return_md: bool = Form(True),
    return_images: bool = Form(True),
    response_format_zip: bool = Form(True),
    start_page_id: int = Form(0),
    end_page_id: int = Form(99999),
):
    """处理文件转换"""
    out_dir = None
    api_task_ids: List[str] = []
    keep_out_dir = False
    try:
        # parse_method 只接受已知值，且不作为输出路径
        if parse_method not in {"auto", "ocr", "txt", "vlm"}:
            return JSONResponse(
                status_code=400,
                content={"error": f"不支持的解析方法: {parse_method}"},
            )
        # 忽略客户端 output_dir，使用服务端 per-request 子目录，避免跨任务读取；
        # 日志里用 repr 截断，防止客户端值携带换行/控制字符污染日志
        if output_dir and output_dir not in ("./output", ""):
            logger.warning(
                f"/file_parse 已忽略客户端 output_dir: {_safe_log_value(output_dir)}"
            )

        # 先按文件名校验全部后缀（不读取内容），全部通过后才创建本次请求的
        # 输出目录，避免 400 路径留下空目录
        file_paths, bad_suffix = _validated_upload_paths(files)
        if bad_suffix is not None:
            return JSONResponse(
                status_code=400,
                content={"error": f"不支持的文件类型: {bad_suffix}"}
            )
        assert file_paths is not None  # 仅供类型检查收窄

        out_dir = _new_file_parse_output_dir()

        # 处理上传的文件
        pdf_file_names = []
        pdf_bytes_list = []
        suffix_list = []

        for file, file_path in zip(files, file_paths):
            # 创建临时文件以便使用read_fn
            # 服务端生成临时名，避免用上传文件名拼路径
            temp_path = out_dir / f"temp_{uuid.uuid4().hex}{file_path.suffix.lower() or '.pdf'}"
            try:
                await _stream_upload_to_path(file, str(temp_path))
                pdf_bytes = read_fn(temp_path)
                pdf_bytes_list.append(pdf_bytes)
                pdf_file_names.append(sanitize_filename(file_path.stem))
                # 4.x 按路径后缀判断文件类型；图片必须保留原后缀，不能统一写成 .pdf
                suffix_list.append(file_path.suffix.lower() or ".pdf")
            except Exception as e:
                return JSONResponse(
                    status_code=400,
                    content={"error": f"加载文件失败: {str(e)}"}
                )
            finally:
                # 无论成功/失败都清理临时文件
                try:
                    os.remove(temp_path)
                except FileNotFoundError:
                    pass
        
        # /file_parse 直接调用的 API 请求也登记到任务列表，便于 WebUI/监控查看
        for idx, pdf_name in enumerate(pdf_file_names):
            display_name = sanitize_filename(file_paths[idx].name) if idx < len(file_paths) else pdf_name
            tid = task_manager.create_task(display_name, origin="api")
            task = task_manager.get_task(tid)
            if task is not None:
                task.size = len(pdf_bytes_list[idx]) if idx < len(pdf_bytes_list) else 0
                task.kind = "direct"
            # 先进入每卡统一队列等待槽位；拿到槽位后才置 PROCESSING
            task_manager.update_task_status(tid, TaskStatus.QUEUED, 0, "等待GPU槽位")
            api_task_ids.append(tid)

        # 设置语言列表
        actual_lang_list = lang_list
        if len(actual_lang_list) != len(pdf_file_names):
            actual_lang_list = [actual_lang_list[0] if actual_lang_list else "ch"] * len(pdf_file_names)
        
        parsed_dirs = [None] * len(pdf_file_names)
        # 如果MinerU可用，使用与sample文件相同的转换方法
        if MINERU_AVAILABLE:
            # 使用新的转换方法，与sample文件保持一致
            for i, (pdf_name, pdf_bytes, suffix) in enumerate(zip(pdf_file_names, pdf_bytes_list, suffix_list)):
                # 创建临时文件；保留原后缀，4.x 靠后缀识别 PDF/图片
                # 服务端生成临时名，避免用上传文件名拼路径
                temp_path = out_dir / f"temp_{uuid.uuid4().hex}{suffix}"
                with open(temp_path, "wb") as f:
                    f.write(pdf_bytes)
                
                try:
                    # 使用parse_pdf函数进行转换（v0.9.0: 与队列共享全局 GPU 槽位，总并发 2）
                    is_ocr = parse_method == 'ocr'
                    sync_task_id = api_task_ids[i] if i < len(api_task_ids) else None

                    async def _progress(progress, message, _tid=sync_task_id):
                        if not _tid:
                            return
                        task = task_manager.get_task(_tid)
                        if task is not None and task.status == TaskStatus.PROCESSING:
                            task_manager.update_task_status(
                                _tid, TaskStatus.PROCESSING, progress, message
                            )

                    # 每卡统一队列：UI/API/file_parse 共用 2 个槽位，其余在此等待
                    async with task_manager.card_slots:
                        if sync_task_id:
                            queued_task = task_manager.get_task(sync_task_id)
                            if queued_task is not None and queued_task.status == TaskStatus.QUEUED:
                                task_manager.update_task_status(
                                    sync_task_id, TaskStatus.PROCESSING, 20, "开始处理文件"
                                )
                        result = await parse_pdf(
                            doc_path=str(temp_path),
                            output_dir=str(out_dir),
                            end_page_id=end_page_id,
                            is_ocr=is_ocr,
                            formula_enable=formula_enable,
                            table_enable=table_enable,
                            language=actual_lang_list[i] if i < len(actual_lang_list) else actual_lang_list[0],
                            backend=backend,
                            url=server_url,
                            progress_callback=_progress,
                        )
                    
                    if result is None:
                        logger.error(f"转换文件失败: {pdf_name}")
                        if sync_task_id:
                            task_manager.update_task_status(
                                sync_task_id, TaskStatus.FAILED, 0, "解析失败", "解析过程中出现错误"
                            )
                    else:
                        parsed_dirs[i] = result[0]
                        keep_out_dir = True
                        if sync_task_id:
                            task_obj = task_manager.get_task(sync_task_id)
                            if task_obj is not None:
                                task_obj.result_path = result[0]
                            persist_task_source(
                                result[0],
                                file_paths[i].name if i < len(file_paths) else f"{pdf_name}{suffix}",
                                content=pdf_bytes,
                            )
                            task_manager.update_task_status(
                                sync_task_id, TaskStatus.COMPLETED, 100, "转换完成"
                            )
                    
                finally:
                    # 清理临时文件
                    if temp_path.exists():
                        os.remove(temp_path)
        else:
            # 简化版本，创建示例文件
            logger.info("使用简化版本处理文件")
        
        # 创建ZIP文件
        import tempfile
        zip_fd, zip_path = tempfile.mkstemp(suffix=".zip", prefix="mineru_results_")
        os.close(zip_fd)
        
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for idx, pdf_name in enumerate(pdf_file_names):
                safe_pdf_name = sanitize_filename(pdf_name)
                # parse_pdf 返回的 local_md_dir 就是实际输出目录（vlm）
                parse_dir = parsed_dirs[idx] if idx < len(parsed_dirs) else None
                if parse_dir and not _path_within_root(parse_dir, out_dir):
                    parse_dir = None
                if not parse_dir or not os.path.exists(parse_dir):
                    # 旧目录结构兜底：固定使用 vlm，不使用客户端 parse_method 拼路径
                    parse_dir = str(_safe_path_within(out_dir, pdf_name, "vlm"))

                if not os.path.exists(parse_dir):
                    # 创建示例markdown文件
                    md_content = f"""# {pdf_name}

这是一个示例Markdown文件，由MinerU Web界面生成。

## 文件信息
- 文件名: {pdf_name}
- 处理时间: {time.strftime('%Y-%m-%d %H:%M:%S')}
- 后端: {backend}
- 解析方法: {parse_method}

## 说明
这是一个简化版本的MinerU Web界面，用于演示基本功能。
要使用完整的PDF转换功能，请确保安装了完整的MinerU环境。

## 功能特性
- 多文件上传
- 文件类型检查
- ZIP文件生成
- 中文界面支持
"""
                    zf.writestr(f"{safe_pdf_name}/{safe_pdf_name}.md", md_content)
                else:
                    # 写入实际的Markdown文件（文件名带时间戳，用 glob 找）
                    if return_md:
                        md_files = glob.glob(os.path.join(glob.escape(parse_dir), "*.md"))
                        if md_files:
                            zf.write(
                                md_files[0],
                                arcname=os.path.join(safe_pdf_name, f"{safe_pdf_name}.md"),
                            )

                    # 写入图片（jpg/png 等）
                    if return_images:
                        images_dir = os.path.join(parse_dir, "images")
                        if os.path.exists(images_dir):
                            image_paths = glob.glob(os.path.join(glob.escape(images_dir), "*"))
                            for image_path in image_paths:
                                if os.path.isfile(image_path):
                                    zf.write(
                                        image_path,
                                        arcname=os.path.join(
                                            safe_pdf_name, "images", os.path.basename(image_path)
                                        ),
                                    )

                    # 写入源 PDF/图片（/file_parse 同步 ZIP 也包含源文件）
                    source_dir = os.path.join(parse_dir, "source")
                    if os.path.exists(source_dir):
                        source_paths = glob.glob(os.path.join(glob.escape(source_dir), "*"))
                        for source_path in source_paths:
                            if os.path.isfile(source_path):
                                zf.write(
                                    source_path,
                                    arcname=os.path.join(
                                        safe_pdf_name, "source", os.path.basename(source_path)
                                    ),
                                )
        
        # 根据参数决定返回格式
        if response_format_zip:
            # 返回ZIP文件
            return FileResponse(
                path=zip_path,
                media_type="application/zip",
                filename=f"{safe_pdf_name}.zip",
                background=BackgroundTask(cleanup_file, zip_path)
            )
        else:
            # 返回JSON格式，包含Markdown内容
            md_content = ""
            txt_content = ""
            
            # 尝试读取Markdown文件内容
            for idx, pdf_name in enumerate(pdf_file_names):
                # 使用原始文件名进行匹配，因为实际目录名保留了中文字符
                logger.info(f"Looking for markdown file for: {pdf_name}")

                # 优先使用 parse_pdf 返回的实际输出目录
                result_dir = parsed_dirs[idx] if idx < len(parsed_dirs) else None
                if result_dir and _path_within_root(result_dir, out_dir) and os.path.exists(result_dir):
                    md_files = glob.glob(os.path.join(glob.escape(result_dir), "*.md"))
                    if md_files:
                        with open(md_files[0], "r", encoding="utf-8") as f:
                            txt_content = f.read()
                        md_content = replace_image_with_base64(txt_content, result_dir)
                        logger.info(
                            f"Loaded markdown from result dir: {result_dir}, "
                            f"length: {len(md_content)}"
                        )
                        break

                # 兼容旧目录结构：搜索 temp_ 开头的目录
                all_temp_dirs = glob.glob(os.path.join(str(out_dir), "temp_*"))
                logger.info(f"Found all temp directories: {all_temp_dirs}")
                
                # 查找包含文件名的目录
                matching_dirs = []
                for temp_dir in all_temp_dirs:
                    dir_name = os.path.basename(temp_dir)
                    # 检查目录名是否包含文件名（去掉扩展名）
                    file_stem = os.path.splitext(pdf_name)[0]
                    # 将文件名中的连字符替换为下划线进行匹配
                    file_stem_normalized = file_stem.replace('-', '_')
                    if file_stem_normalized in dir_name:
                        matching_dirs.append(temp_dir)
                
                logger.info(f"Found matching directories for {pdf_name}: {matching_dirs}")
                
                if matching_dirs:
                    # 选择最新的目录（按时间戳排序）
                    matching_dirs.sort(reverse=True)
                    parse_dir = matching_dirs[0]
                    logger.info(f"Using directory: {parse_dir}")
                    
                    # 构建vlm子目录路径（固定 vlm，不使用客户端 parse_method）
                    vlm_dir = os.path.join(parse_dir, "vlm")
                    
                    if os.path.exists(vlm_dir):
                        # 查找md文件
                        md_files = glob.glob(os.path.join(glob.escape(vlm_dir), "*.md"))
                        logger.info(f"Found markdown files in {vlm_dir}: {md_files}")
                        
                        if md_files:
                            md_path = md_files[0]  # 使用第一个md文件
                            logger.info(f"Using markdown file: {md_path}")
                            
                            if os.path.exists(md_path):
                                with open(md_path, 'r', encoding='utf-8') as f:
                                    txt_content = f.read()
                                # 转换图片为base64 - 使用Markdown文件所在目录作为基础路径
                                md_content = replace_image_with_base64(txt_content, vlm_dir)
                                logger.info(f"Successfully loaded markdown content, length: {len(md_content)}")
                                break
                            else:
                                logger.warning(f"Markdown file does not exist: {md_path}")
                        else:
                            logger.warning(f"No markdown files found in: {vlm_dir}")
                    else:
                        logger.warning(f"VLM directory does not exist: {vlm_dir}")
                else:
                    logger.warning(f"No directories found containing filename: {pdf_name}")
                    continue
            
            # 如果没有找到Markdown文件，使用示例内容
            if not md_content:
                md_content = f"""# {pdf_file_names[0] if pdf_file_names else 'Unknown'}

这是一个示例Markdown文件，由MinerU Web界面生成。

## 文件信息
- 文件名: {pdf_file_names[0] if pdf_file_names else 'Unknown'}
- 处理时间: {time.strftime('%Y-%m-%d %H:%M:%S')}
- 后端: {backend}
- 解析方法: {parse_method}

## 说明
这是一个简化版本的MinerU Web界面，用于演示基本功能。
要使用完整的PDF转换功能，请确保安装了完整的MinerU环境。

## 功能特性
- 多文件上传
- 文件类型检查
- ZIP文件生成
- 中文界面支持
"""
                txt_content = md_content
            
            return JSONResponse(content={
                "md_content": md_content,
                "txt_content": txt_content,
                "archive_zip_path": zip_path,
                "new_pdf_path": "",
                "file_name": pdf_file_names[0] if pdf_file_names else "unknown"
            })
        
    except ControlNotReady as e:
        # 严格让卡：控制面未加载/加载失败时明确失败，绝不能返回示例内容冒充成功
        logger.warning(f"/file_parse 被控制面拒绝: {e.code}")
        return JSONResponse(
            status_code=503,
            content={"ok": False, "error": e.code},
        )
    except Exception as e:
        logger.exception(e)
        return JSONResponse(
            status_code=500,
            content={"error": f"处理文件失败: {str(e)}"}
        )
    finally:
        # 异常/降级分支里仍未结束的 /file_parse 任务标记失败，避免永远停在解析中
        for tid in api_task_ids:
            task = task_manager.get_task(tid)
            if task is not None and task.status in (TaskStatus.QUEUED, TaskStatus.PROCESSING):
                task_manager.update_task_status(
                    tid, TaskStatus.FAILED, 0, "解析失败", "解析未完成"
                )
        # 成功解析的结果目录保留（task.result_path 指向），供 08 工作台/接口按
        # task_id 查看与缓存，后续由生命周期清理按保留策略回收；失败/拒绝请求立即清理。
        if out_dir is not None and not keep_out_dir:
            shutil.rmtree(out_dir, ignore_errors=True)

@app.post("/convert_to_pdf")
async def convert_to_pdf(file: UploadFile = File(...)):
    """将非PDF文件转换为PDF格式"""
    try:
        # 读取文件内容
        content = await file.read()
        # 外部调用方可能 URL 编码文件名，先还原（见 decode_filename）
        file.filename = decode_filename(file.filename)
        file_path = Path(file.filename)
        
        # 检查文件类型
        if file_path.suffix.lower().lstrip(".") in pdf_suffixes:
            # 已经是PDF文件，直接返回
            return FileResponse(
                path=None,
                media_type="application/pdf",
                filename=file.filename,
                content=content
            )
        elif file_path.suffix.lower().lstrip(".") in image_suffixes:
            # 图片文件，使用to_pdf函数转换
            temp_path = Path("./temp") / f"temp_{file_path.name}"
            temp_path.parent.mkdir(exist_ok=True)
            
            # 保存临时文件
            with open(temp_path, "wb") as f:
                f.write(content)
            
            try:
                # 使用to_pdf函数转换
                pdf_path = to_pdf(str(temp_path))
                
                # 读取转换后的PDF文件
                with open(pdf_path, "rb") as f:
                    pdf_content = f.read()
                
                # 清理临时文件
                os.remove(temp_path)
                os.remove(pdf_path)
                
                return FileResponse(
                    path=None,
                    media_type="application/pdf",
                    filename=file_path.stem + ".pdf",
                    content=pdf_content
                )
            except Exception as e:
                # 清理临时文件
                if temp_path.exists():
                    os.remove(temp_path)
                raise e
        else:
            return JSONResponse(
                status_code=400,
                content={"error": f"不支持的文件类型: {file_path.suffix}"}
            )
            
    except Exception as e:
        logger.exception(e)
        return JSONResponse(
            status_code=500,
            content={"error": f"文件转换失败: {str(e)}"}
        )

@app.get("/list_output_files")
async def list_output_files():
    """列出输出目录中的文件"""
    try:
        output_dir = "./output"
        if not os.path.exists(output_dir):
            return JSONResponse(content=[])
        
        files = []
        for item in os.listdir(output_dir):
            item_path = os.path.join(output_dir, item)
            if os.path.isfile(item_path):
                files.append({"name": item, "type": "文件"})
            elif os.path.isdir(item_path):
                files.append({"name": item, "type": "目录"})
        
        return JSONResponse(content=files)
    except Exception as e:
        logger.exception(e)
        return JSONResponse(
            status_code=500,
            content={"error": f"列出文件失败: {str(e)}"}
        )

@app.post("/delete_output_files")
async def delete_output_files(request: dict):
    """删除输出目录中的文件"""
    try:
        output_dir = "./output"
        deleted_files = []
        files = request.get("files", [])
        
        for filename in files:
            file_path = os.path.join(output_dir, filename)
            if os.path.exists(file_path):
                if os.path.isfile(file_path):
                    os.remove(file_path)
                    deleted_files.append(filename)
                elif os.path.isdir(file_path):
                    import shutil
                    shutil.rmtree(file_path)
                    deleted_files.append(filename)
        
        return JSONResponse(content={"deleted": deleted_files})
    except Exception as e:
        logger.exception(e)
        return JSONResponse(
            status_code=500,
            content={"error": f"删除文件失败: {str(e)}"}
        )

@app.get("/download_file/{filename}")
async def download_file(filename: str):
    """下载单个文件的处理结果目录（ZIP打包）"""
    try:
        output_dir = "./output"
        
        # 检查是否是完整的文件路径（用于进度接口生成的zip文件）
        full_path = os.path.join(output_dir, filename)
        if os.path.isfile(full_path):
            # 直接返回该文件
            return FileResponse(
                path=full_path,
                filename=os.path.basename(full_path),
                media_type="application/zip",
                background=BackgroundTask(lambda: os.remove(full_path))  # 下载后删除临时文件
            )
        
        target_dir = None
        
        # 优先策略：从 file_list.json 中查找对应的 taskId，直接计算目录名
        try:
            file_list = load_server_file_list()
            for file_info in file_list:
                if file_info.get("name") == filename and file_info.get("taskId"):
                    task_id = file_info["taskId"]
                    # 计算目录名前缀：taskId 替换连字符为下划线
                    task_id_prefix = task_id.replace('-', '_')
                    
                    # 在 output 目录下查找以 taskId_prefix 开头的目录
                    if os.path.exists(output_dir):
                        for item in os.listdir(output_dir):
                            item_path = os.path.join(output_dir, item)
                            if os.path.isdir(item_path) and item.startswith(task_id_prefix):
                                target_dir = item
                                logger.info(f"通过 taskId 找到目录: {target_dir}")
                                break
                    
                    if target_dir:
                        break
        except Exception as e:
            logger.warning(f"通过 taskId 查找目录失败: {e}")
        
        # 备用策略：使用原来的文件名匹配逻辑
        if not target_dir:
            logger.info(f"使用备用策略查找目录: {filename}")
            safe_filename = safe_stem(filename)
            
            # 查找匹配的目录
            matching_dirs = []
            if os.path.exists(output_dir):
                for item in os.listdir(output_dir):
                    item_path = os.path.join(output_dir, item)
                    if os.path.isdir(item_path):
                        # 检查是否匹配 temp_{safe_filename}_{timestamp} 格式
                        if item.startswith(f"temp_{safe_filename}_"):
                            matching_dirs.append(item)
                        # 也检查旧的格式 {safe_filename}_{timestamp}（向后兼容）
                        elif item.startswith(f"{safe_filename}_"):
                            matching_dirs.append(item)
            
            if not matching_dirs:
                # 如果没找到，尝试更宽松的匹配（处理中文文件名编码问题）
                logger.info(f"未找到精确匹配，尝试宽松匹配文件名: {filename}")
                filename_without_ext = Path(filename).stem
                safe_filename_loose = re.sub(r'[^\w\u4e00-\u9fff]', '_', filename_without_ext)  # 保留中文字符
                
                for item in os.listdir(output_dir):
                    item_path = os.path.join(output_dir, item)
                    if os.path.isdir(item_path):
                        # 检查是否包含文件名的主要部分
                        if (f"temp_{safe_filename_loose}_" in item or
                            f"{safe_filename_loose}_" in item):
                            matching_dirs.append(item)
            
            if matching_dirs:
                # 如果有多个匹配的目录，选择最新的（按时间戳排序）
                matching_dirs.sort(reverse=True)
                target_dir = matching_dirs[0]
                logger.info(f"通过文件名匹配找到目录: {target_dir}")
        
        if not target_dir:
            return JSONResponse(
                status_code=404,
                content={"error": f"未找到文件 {filename} 的处理结果"}
            )
        
        file_path = os.path.join(output_dir, target_dir)
        
        # 创建ZIP文件
        zip_path = f"{file_path}.zip"
        
        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zipf:
            for root, dirs, files in os.walk(file_path):
                for file in files:
                    file_path_full = os.path.join(root, file)
                    arcname = os.path.relpath(file_path_full, file_path)
                    zipf.write(file_path_full, arcname)
        
        # 返回ZIP文件
        safe_filename = safe_stem(filename)
        return FileResponse(
            path=zip_path,
            filename=f"{safe_filename}.zip",
            media_type="application/zip",
            background=BackgroundTask(lambda: os.remove(zip_path))  # 下载后删除临时ZIP文件
        )
            
    except Exception as e:
        logger.exception(e)
        return JSONResponse(
            status_code=500,
            content={"error": f"下载文件失败: {str(e)}"}
        )


@app.get("/api/download_zip")
async def download_zip(task_id: Optional[str] = None, files: Optional[str] = None, object_id: Optional[str] = None):
    """直接获取 ZIP（同步），压缩内容与「输出文件」中的打包下载一致。
    原有下载接口（/download_file、/download_all 等）逻辑与参数不变。

    参数（可选，组合使用）：
      - task_id: 打包指定任务的产物目录
      - files:   文件名列表（逗号分隔），如 files=a.pdf,b.pdf
      - 都不传:  打包所有已完成文件
    返回 application/zip（FileResponse），下载后清理临时文件。
    """
    try:
        # 必须显式指定打包范围：此前无参会打包全部已完成文件，中心 object_id 路径若未改写
        # 成交互参数会误触发全量打包（信息泄露/资源放大），这里 fail-closed。
        if object_id is not None:
            return JSONResponse(status_code=400, content={"error": "object_id 不支持，请使用 task_id"})
        if not task_id and not files:
            return JSONResponse(status_code=400, content={"error": "缺少 task_id 或 files 参数"})
        output_dir = "./output"

        def _find_dir_by_task_id(tid: str):
            # 优先按任务记录的真实结果目录定位（/file_parse 等目录名不含 task_id）
            task = task_manager.get_task(tid)
            rp = getattr(task, "result_path", None) if task is not None else None
            if rp:
                try:
                    rel = os.path.relpath(os.path.abspath(rp), os.path.abspath(output_dir))
                    if not rel.startswith(".."):
                        top = rel.split(os.sep)[0]
                        if top and os.path.isdir(os.path.join(output_dir, top)):
                            return top
                except (OSError, ValueError):
                    pass
            # 复用 /download_file 的 taskId 定位：taskId 去连字符为前缀匹配 output 目录
            prefix = tid.replace('-', '_')
            if os.path.exists(output_dir):
                for item in os.listdir(output_dir):
                    if os.path.isdir(os.path.join(output_dir, item)) and item.startswith(prefix):
                        return item
            return None

        def _find_dir_by_filename(filename: str):
            # 复用 /download_file 定位：file_list.json 的 taskId 优先，再文件名前缀匹配
            try:
                for fi in load_server_file_list():
                    if fi.get("name") == filename and fi.get("taskId"):
                        d = _find_dir_by_task_id(fi["taskId"])
                        if d:
                            return d
            except Exception:
                pass
            stem = safe_stem(filename)
            matching = []
            if os.path.exists(output_dir):
                for item in os.listdir(output_dir):
                    if os.path.isdir(os.path.join(output_dir, item)) and (
                        item.startswith(f"temp_{stem}_") or item.startswith(f"{stem}_")
                    ):
                        matching.append(item)
            if matching:
                matching.sort(reverse=True)  # 多个时取最新
                return matching[0]
            return None

        # 确定打包范围
        target_dirs = []
        if task_id:
            d = _find_dir_by_task_id(task_id)
            if d:
                target_dirs.append(d)
        elif files:
            for fn in files.split(','):
                fn = fn.strip()
                if fn:
                    d = _find_dir_by_filename(fn)
                    if d and d not in target_dirs:
                        target_dirs.append(d)
        else:
            # 全部已完成文件
            try:
                for fi in load_server_file_list():
                    if fi.get("status") == "completed" and fi.get("taskId"):
                        d = _find_dir_by_task_id(fi["taskId"])
                        if d and d not in target_dirs:
                            target_dirs.append(d)
            except Exception:
                pass

        if not target_dirs:
            return JSONResponse(status_code=404, content={"error": "未找到匹配的处理结果"})

        # 打包（与 /download_file 一致：os.walk + 相对 arcname；多目录以目录名作前缀避免覆盖）
        zip_fd, zip_path = tempfile.mkstemp(suffix=".zip", prefix="mineru_api_zip_")
        os.close(zip_fd)
        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zipf:
            for d in target_dirs:
                dir_full = os.path.join(output_dir, d)
                for root, _dirs, fs in os.walk(dir_full):
                    for f in fs:
                        fp = os.path.join(root, f)
                        arcname = os.path.join(d, os.path.relpath(fp, dir_full))
                        zipf.write(fp, arcname)

        # zip 命名
        if task_id:
            zip_name = f"{task_id}.zip"
        elif files:
            first = files.split(',')[0].strip()
            zip_name = f"{safe_stem(first)}.zip" if len(target_dirs) == 1 else "files.zip"
        else:
            zip_name = "mineru_results.zip"

        return FileResponse(
            path=zip_path,
            filename=zip_name,
            media_type="application/zip",
            background=BackgroundTask(lambda: os.remove(zip_path))
        )
    except Exception as e:
        logger.exception(e)
        return JSONResponse(status_code=500, content={"error": f"打包失败: {str(e)}"})


@app.get("/output/raw/{filename:path}")
async def get_output_file(filename: str):
    """直接从 ./output 目录安全地返回文件（用于PDF预览）。"""
    try:
        base_dir = os.path.abspath("./output")
        # 仅允许访问 output 下文件，禁止路径穿越
        requested_path = os.path.abspath(os.path.join(base_dir, filename))
        if not requested_path.startswith(base_dir + os.sep) and requested_path != base_dir:
            return JSONResponse(status_code=403, content={"error": "禁止的路径"})

        if not os.path.exists(requested_path) or not os.path.isfile(requested_path):
            return JSONResponse(status_code=404, content={"error": "文件不存在"})

        # 简单的内容类型判断
        media_type = "application/pdf" if requested_path.lower().endswith(".pdf") else "application/octet-stream"
        # 强制内联显示，避免浏览器下载（不携带非ASCII文件名，避免编码问题导致500）
        headers = {"Content-Disposition": "inline"}
        return FileResponse(path=requested_path, media_type=media_type, headers=headers)
    except Exception as e:
        logger.exception(e)
        return JSONResponse(status_code=500, content={"error": f"读取文件失败: {str(e)}"})

@app.get("/download_all")
async def download_all():
    """下载所有处理成功的文件目录（ZIP打包）"""
    try:
        output_dir = "./output"
        if not os.path.exists(output_dir):
            return JSONResponse(
                status_code=404,
                content={"error": "输出目录不存在"}
            )
        
        # 从 file_list.json 中获取已完成的任务
        file_list = load_server_file_list()
        completed_files = []
        
        for file_info in file_list:
            if file_info.get("status") == "completed" and file_info.get("taskId"):
                filename = file_info.get("name")
                task_id = file_info.get("taskId")
                
                # 计算目录名前缀：taskId 替换连字符为下划线
                task_id_prefix = task_id.replace('-', '_')
                
                # 在 output 目录下查找以 taskId_prefix 开头的目录
                for item in os.listdir(output_dir):
                    item_path = os.path.join(output_dir, item)
                    if os.path.isdir(item_path) and item.startswith(task_id_prefix):
                        # 验证目录中是否包含 .md 文件（确保处理完成）
                        has_md = False
                        for root, _, files in os.walk(item_path):
                            if any(f.lower().endswith('.md') for f in files):
                                has_md = True
                                break
                        
                        if has_md:
                            completed_files.append({
                                "filename": filename,
                                "task_id": task_id,
                                "directory": item,
                                "path": item_path
                            })
                            logger.info(f"找到已完成文件: {filename} -> {item}")
                        break

        if not completed_files:
            return JSONResponse(
                status_code=404,
                content={"error": "没有可下载的已完成文件"}
            )
        
        # 归档名：all_results_{时间戳}.zip
        timestamp = time.strftime("%y%m%d_%H%M%S")
        zip_filename = f"all_results_{timestamp}.zip"
        zip_path = os.path.join(output_dir, zip_filename)
        
        # 创建ZIP，保持完整相对路径（相对 output 根）
        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zipf:
            for file_info in completed_files:
                dir_path = file_info["path"]
                for root, _, files in os.walk(dir_path):
                    for file in files:
                        file_path_full = os.path.join(root, file)
                        arcname = os.path.relpath(file_path_full, output_dir)
                        zipf.write(file_path_full, arcname)
        
        logger.info(f"成功打包 {len(completed_files)} 个已完成文件")
        return FileResponse(
            path=zip_path,
            filename=zip_filename,
            media_type="application/zip",
            background=BackgroundTask(lambda: os.remove(zip_path))
        )
        
    except Exception as e:
        logger.exception(e)
        return JSONResponse(
            status_code=500,
            content={"error": f"下载所有文件失败: {str(e)}"}
        )

@app.post("/download_all")
async def download_all_selected(request: dict):
    """按本次任务提供的文件列表打包下载（支持文件和目录）。
    请求体示例: {"files": ["a.pdf", "b.pdf", "output_dir/"]}
    """
    try:
        output_dir = "./output"
        if not os.path.exists(output_dir):
            return JSONResponse(status_code=404, content={"error": "输出目录不存在"})

        file_names = request.get("files", []) or []
        if not isinstance(file_names, list) or not file_names:
            return JSONResponse(status_code=400, content={"error": "缺少待打包文件列表"})

        # 直接在输出目录中查找用户选择的文件和目录
        selected_items = []
        
        # 方法1: 直接匹配文件名和目录名
        if os.path.exists(output_dir):
            for item_name in os.listdir(output_dir):
                item_path = os.path.join(output_dir, item_name)
                
                # 检查是否直接匹配用户选择的项目名
                for filename in file_names:
                    if item_name == filename:
                        selected_items.append({
                            'name': item_name,
                            'path': item_path,
                            'is_dir': os.path.isdir(item_path),
                            'is_file': os.path.isfile(item_path)
                        })
                        logger.info(f"直接匹配找到: {item_name} ({'目录' if os.path.isdir(item_path) else '文件'})")
                        break
                    elif os.path.isdir(item_path):
                        # 检查目录名是否包含用户选择的文件名（用于处理任务目录）
                        file_stem = Path(filename).stem
                        if (file_stem in item_name or 
                            item_name.startswith(file_stem)):
                            selected_items.append({
                                'name': item_name,
                                'path': item_path,
                                'is_dir': True,
                                'is_file': False
                            })
                            logger.info(f"目录匹配找到: {item_name} (对应文件: {filename})")
                            break
        
        # 方法2: 通过file_list.json查找对应的taskId目录（作为备用）
        if not selected_items:
            try:
                server_list = load_server_file_list()
                for filename in file_names:
                    for item in server_list:
                        if item.get("name") == filename:
                            task_id = item.get("taskId") or item.get("task_id")
                            if task_id:
                                task_id_prefix = task_id.replace('-', '_')
                                if os.path.exists(output_dir):
                                    for item_name in os.listdir(output_dir):
                                        item_path = os.path.join(output_dir, item_name)
                                        if (os.path.isdir(item_path) and 
                                            item_name.startswith(task_id_prefix)):
                                            selected_items.append({
                                                'name': item_name,
                                                'path': item_path,
                                                'is_dir': True,
                                                'is_file': False
                                            })
                                            logger.info(f"通过taskId找到目录: {item_name} (对应文件: {filename})")
                                            break
                            break
            except Exception as e:
                logger.warning(f"通过file_list.json查找目录失败: {e}")

        if not selected_items:
            return JSONResponse(status_code=404, content={"error": "没有可下载的文件或目录"})

        timestamp = time.strftime("%y%m%d_%H%M%S")
        zip_filename = f"selected_outputs_{timestamp}.zip"
        zip_path = os.path.join(output_dir, zip_filename)

        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zipf:
            total_items = len(selected_items)
            for i, item in enumerate(selected_items):
                item_name = item['name']
                item_path = item['path']
                
                if item['is_dir']:
                    logger.info(f"正在打包目录 {i+1}/{total_items}: {item_name}")
                    for root, _, files in os.walk(item_path):
                        for file in files:
                            file_path_full = os.path.join(root, file)
                            arcname = os.path.relpath(file_path_full, output_dir)
                            zipf.write(file_path_full, arcname)
                    logger.info(f"已打包目录 {i+1}/{total_items}: {item_name}")
                elif item['is_file']:
                    logger.info(f"正在打包文件 {i+1}/{total_items}: {item_name}")
                    arcname = os.path.relpath(item_path, output_dir)
                    zipf.write(item_path, arcname)
                    logger.info(f"已打包文件 {i+1}/{total_items}: {item_name}")

        return FileResponse(
            path=zip_path,
            filename=zip_filename,
            media_type="application/zip",
            background=BackgroundTask(lambda: os.remove(zip_path))
        )

    except Exception as e:
        logger.exception(e)
        return JSONResponse(status_code=500, content={"error": f"下载所有文件失败: {str(e)}"})


# 用于存储打包进度的全局字典
download_progress = {}

# 新增进度追踪打包下载接口
@app.post("/download_all_with_progress")
async def download_all_with_progress(request: dict):
    """按本次任务提供的文件列表打包下载（支持文件和目录），支持进度反馈。
    请求体示例: {"files": ["a.pdf", "b.pdf", "output_dir/"]}
    """
    try:
        output_dir = "./output"
        if not os.path.exists(output_dir):
            return JSONResponse(status_code=404, content={"error": "输出目录不存在"})

        file_names = request.get("files", []) or []
        if not isinstance(file_names, list) or not file_names:
            return JSONResponse(status_code=400, content={"error": "缺少待打包文件列表"})

        # 直接在输出目录中查找用户选择的文件对应的目录
        selected_dirs = []
        
        # 方法1: 直接匹配文件名
        if os.path.exists(output_dir):
            for item_name in os.listdir(output_dir):
                item_path = os.path.join(output_dir, item_name)
                if os.path.isdir(item_path):
                    # 检查目录名是否包含用户选择的文件名
                    for filename in file_names:
                        # 移除文件扩展名进行匹配
                        file_stem = Path(filename).stem
                        if (item_name == filename or 
                            file_stem in item_name or 
                            item_name.startswith(file_stem)):
                            selected_dirs.append(item_name)
                            logger.info(f"直接匹配找到目录: {item_name} (对应文件: {filename})")
                            break
        
        # 方法2: 通过file_list.json查找对应的taskId目录（作为备用）
        if not selected_dirs:
            try:
                server_list = load_server_file_list()
                for filename in file_names:
                    for item in server_list:
                        if item.get("name") == filename:
                            task_id = item.get("taskId") or item.get("task_id")
                            if task_id:
                                task_id_prefix = task_id.replace('-', '_')
                                if os.path.exists(output_dir):
                                    for item_name in os.listdir(output_dir):
                                        item_path = os.path.join(output_dir, item_name)
                                        if (os.path.isdir(item_path) and 
                                            item_name.startswith(task_id_prefix)):
                                            selected_dirs.append(item_name)
                                            logger.info(f"通过taskId找到目录: {item_name} (对应文件: {filename})")
                                            break
                            break
            except Exception as e:
                logger.warning(f"通过file_list.json查找目录失败: {e}")

        if not selected_dirs:
            return JSONResponse(status_code=404, content={"error": "没有可下载的目录"})

        # 生成唯一的任务ID用于跟踪进度
        task_id = str(uuid.uuid4())
        
        # 初始化进度
        download_progress[task_id] = {
            "status": "start",
            "message": f"开始打包 {len(selected_dirs)} 个目录",
            "current_dir": "-",
            "packed_count": 0,
            "total_count": len(selected_dirs),
            "progress": 0
        }
        
        # 创建最终的ZIP文件
        timestamp = time.strftime("%y%m%d_%H%M%S")
        zip_filename = f"all_results_with_progress_{timestamp}.zip"
        final_zip_path = os.path.join(output_dir, zip_filename)

        total_dirs = len(selected_dirs)
        
        # 异步执行打包任务
        def do_pack():
            try:
                with zipfile.ZipFile(final_zip_path, 'w', zipfile.ZIP_DEFLATED) as final_zip:
                    for i, directory in enumerate(selected_dirs):
                        # 更新进度
                        progress_info = {
                            "status": "packing",
                            "message": f"正在打包 {directory}",
                            "current_dir": directory,
                            "packed_count": i,
                            "total_count": total_dirs,
                            "progress": int((i / total_dirs) * 100) if total_dirs > 0 else 0
                        }
                        download_progress[task_id] = progress_info
                        logger.info(f"正在打包目录 {i+1}/{total_dirs}: {directory}")
                        
                        # 打包目录中的所有文件
                        dir_path = os.path.join(output_dir, directory)
                        for root, _, files in os.walk(dir_path):
                            for file in files:
                                file_path_full = os.path.join(root, file)
                                arcname = os.path.relpath(file_path_full, output_dir)
                                final_zip.write(file_path_full, arcname)
                        
                        # 更新完成进度
                        progress_info = {
                            "status": "packed",
                            "message": f"已打包 {directory}",
                            "current_dir": directory,
                            "packed_count": i + 1,
                            "total_count": total_dirs,
                            "progress": int(((i + 1) / total_dirs) * 100) if total_dirs > 0 else 100
                        }
                        download_progress[task_id] = progress_info
                
                # 完成
                completion_info = {
                    "status": "completed",
                    "message": f"打包完成，共打包 {total_dirs} 个目录",
                    "current_dir": "完成",
                    "packed_count": total_dirs,
                    "total_count": total_dirs,
                    "progress": 100,
                    "download_path": final_zip_path,
                    "filename": os.path.basename(final_zip_path)
                }
                download_progress[task_id] = completion_info
            except Exception as e:
                logger.exception(e)
                error_info = {
                    "status": "error",
                    "message": f"打包失败: {str(e)}",
                    "current_dir": "-",
                    "packed_count": 0,
                    "total_count": 0,
                    "progress": 0
                }
                download_progress[task_id] = error_info
        
        # 在后台线程中执行打包，这样可以返回任务ID立即
        import threading
        thread = threading.Thread(target=do_pack)
        thread.start()
        
        # 返回任务ID，前端将使用此ID查询进度
        return JSONResponse(content={
            "task_id": task_id,
            "status": "started",
            "message": "打包任务已启动",
            "total_count": len(selected_dirs)
        })

    except Exception as e:
        logger.exception(e)
        return JSONResponse(
            status_code=500, 
            content={
                "status": "error",
                "message": f"启动打包任务失败: {str(e)}",
                "current_dir": "-",
                "packed_count": 0,
                "total_count": 0,
                "progress": 0
            }
        )


# 新增查询下载进度的接口
@app.get("/download_progress/{task_id}")
async def get_download_progress(task_id: str):
    """查询指定任务的下载进度"""
    try:
        if task_id in download_progress:
            return JSONResponse(content=download_progress[task_id])
        else:
            return JSONResponse(
                status_code=404, 
                content={
                    "status": "not_found",
                    "message": "任务不存在",
                    "current_dir": "-",
                    "packed_count": 0,
                    "total_count": 0,
                    "progress": 0
                }
            )
    except Exception as e:
        logger.exception(e)
        return JSONResponse(
            status_code=500,
            content={
                "status": "error",
                "message": f"查询进度失败: {str(e)}",
                "current_dir": "-",
                "packed_count": 0,
                "total_count": 0,
                "progress": 0
            }
        )

@app.get("/output/find_pdf")
async def find_pdf(q: str):
    """根据关键词（原始文件名或任务目录名）在 ./output 下寻找可预览的 PDF。
    优先使用 file_list.json 中的 taskId 计算目录名，查找 目录名/auto/目录名+_origin.pdf。
    找不到再使用原来的关键词匹配逻辑。
    返回相对 ./output 的路径，用于 /output/raw/{path} 访问。
    """
    try:
        base_dir = os.path.abspath("./output")
        if not os.path.exists(base_dir):
            return JSONResponse(status_code=404, content={"error": "输出目录不存在"})

        keyword = q or ""
        
        # 优先策略：从 file_list.json 中查找对应的 taskId，通过前缀匹配找到目录
        try:
            file_list = load_server_file_list()
            for file_info in file_list:
                if file_info.get("name") == keyword and file_info.get("taskId"):
                    task_id = file_info["taskId"]
                    # 计算目录名前缀：taskId 替换连字符为下划线
                    task_id_prefix = task_id.replace('-', '_')
                    
                    # 在 output 目录下查找以 taskId_prefix 开头的目录
                    for item in os.listdir(base_dir):
                        item_path = os.path.join(base_dir, item)
                        if os.path.isdir(item_path) and item.startswith(task_id_prefix):
                            # 构造预期的PDF路径：目录名/auto/目录名+_origin.pdf
                            expected_pdf_path = os.path.join(item, "auto", f"{item}_origin.pdf")
                            full_expected_path = os.path.join(base_dir, expected_pdf_path)
                            
                            if os.path.exists(full_expected_path) and os.path.isfile(full_expected_path):
                                logger.info(f"通过 taskId 找到PDF: {expected_pdf_path}")
                                return JSONResponse(content={"path": expected_pdf_path})
        except Exception as e:
            logger.warning(f"通过 taskId 查找PDF失败: {e}")
        
        # 备用策略：使用原来的关键词匹配逻辑
        # 同时尝试原始、safe_stem、连字符替换
        candidates = list({
            keyword,
            safe_stem(keyword),
            Path(keyword).stem,
            safe_stem(Path(keyword).stem),
            (Path(keyword).stem.replace('-', '_') if keyword else "")
        } - {""})

        hit_origin = None
        hit_any = None

        for root, dirs, files in os.walk(base_dir):
            # 仅在 auto 或 vlm 子目录里找
            if os.path.basename(root) not in ("auto", "vlm"):
                continue
            rel_dir = os.path.relpath(root, base_dir)
            for file in files:
                if not file.lower().endswith('.pdf'):
                    continue
                rel_path = os.path.join(rel_dir, file)
                full_path_lower = rel_path.lower()
                # 关键词匹配
                if candidates and not any(c.lower() in full_path_lower for c in candidates):
                    continue
                if file.endswith("_origin.pdf") and hit_origin is None:
                    hit_origin = rel_path
                if hit_any is None:
                    hit_any = rel_path
            # 提前结束：找到优先文件
            if hit_origin:
                break

        chosen = hit_origin or hit_any
        if not chosen:
            return JSONResponse(status_code=404, content={"error": "未找到匹配的PDF"})

        return JSONResponse(content={"path": chosen})
    except Exception as e:
        logger.exception(e)
        return JSONResponse(status_code=500, content={"error": f"查找失败: {str(e)}"})

async def _stream_upload_to_path(upload_file, dest_path: str) -> int:
    """把 UploadFile 分块写入磁盘，避免 GB 级文件整体读入内存。"""
    total = 0
    with open(dest_path, "wb") as out:
        while True:
            chunk = await upload_file.read(1024 * 1024)
            if not chunk:
                break
            out.write(chunk)
            total += len(chunk)
    return total


# 新增的任务管理API端点
@app.post("/api/upload_with_progress")
async def upload_with_progress(
    files: List[UploadFile] = File(...),
    source: str = Form("api"),
    tier: str = Form("standard"),
    x_mineru_placement_id: Optional[str] = Header(default=None, alias="X-Mineru-Placement-Id"),
):
    """上传文件并创建后台处理任务，支持进度条

    source: 任务来源标记（UI 传 "ui"，外部调用方不传默认 "api"），v0.9.2 双道并发用
    tier: 解析档位，standard（默认，质量高）/ flash（快速预览）
    """
    tier = (tier or "standard").strip().lower()
    if tier not in {"flash", "basic", "standard", "advanced"}:
        return JSONResponse(status_code=400, content={"error": f"不支持的解析档位: {tier}"})
    try:
        task_ids = []
        
        for file in files:
            # 外部调用方可能 URL 编码文件名（%XX 形态会撑爆 255 字节落盘上限，Errno 36），先还原
            file.filename = decode_filename(file.filename)
            # 检查文件类型
            file_path = Path(file.filename)
            if file_path.suffix.lower().lstrip(".") not in pdf_suffixes + image_suffixes:
                return JSONResponse(
                    status_code=400,
                    content={"error": f"不支持的文件类型: {file_path.suffix}"}
                )
            
            # 检查是否已经有相同文件名的任务，且状态不是completed或failed
            existing_task = None
            # 仅允许相同 placement 的未完成任务复用，防止跨租户/跨请求复用他人任务
            if x_mineru_placement_id:
                for task in task_manager.tasks.values():
                    if getattr(task, "kind", "task") == "direct":
                        continue
                    if getattr(task, "placement_id", None) != x_mineru_placement_id:
                        continue
                    if task.filename == file.filename and task.status not in [TaskStatus.COMPLETED, TaskStatus.FAILED]:
                        existing_task = task
                        break
            
            if existing_task:
                # 如果存在未完成的相同文件任务，使用现有任务
                task_id = existing_task.task_id
                # 重新设置文件内容
                output_path = os.path.join("./output", f"{task_id}_{file.filename}")
                _ensure_output_dir()
                
                size = await _stream_upload_to_path(file, output_path)
                task_manager.tasks[task_id].size = size  # v0.9.5: 记录文件大小
                task_manager.tasks[task_id].tier = tier

                # 重置任务状态为PENDING并加入队列
                task_manager.update_task_status(task_id, TaskStatus.PENDING, 10, "文件重新上传完成")
                task_manager.add_to_queue(task_id)
            else:
                # 创建新任务
                task_id = task_manager.create_task(file.filename, origin=source)
                if x_mineru_placement_id:
                    task_manager.tasks[task_id].placement_id = x_mineru_placement_id
                
                # 保存文件到output目录
                output_path = os.path.join("./output", f"{task_id}_{file.filename}")
                _ensure_output_dir()
                
                size = await _stream_upload_to_path(file, output_path)
                task_manager.tasks[task_id].size = size  # v0.9.5: 记录文件大小
                task_manager.tasks[task_id].tier = tier

                # 更新任务状态为已上传
                task_manager.update_task_status(task_id, TaskStatus.PENDING, 10, "文件上传完成")
                
                # 自动加入队列
                task_manager.add_to_queue(task_id)
                
            task_ids.append(task_id)
            
        return JSONResponse(content={
            "task_ids": task_ids,
            "queue_status": task_manager.queue_status.value,
            "message": f"成功上传 {len(task_ids)} 个文件，已自动加入队列"
        })
        
    except Exception as e:
        logger.exception(e)
        return JSONResponse(
            status_code=500,
            content={"error": f"上传文件失败: {str(e)}"}
        )

def _require_maintenance_token(x_maintenance_token: Optional[str] = Header(default=None)) -> None:
    """生命周期管理接口：必须带 MINERU_MAINTENANCE_TOKEN（未配置则 fail closed）。"""
    import secrets

    expected = os.getenv("MINERU_MAINTENANCE_TOKEN", "").strip()
    if not expected or not x_maintenance_token or not secrets.compare_digest(x_maintenance_token, expected):
        raise HTTPException(status_code=401, detail="unauthorized")


@app.get("/api/retention")
async def get_retention(x_maintenance_token: Optional[str] = Header(default=None)):
    """读取 71 侧保留策略与当前输出占用。"""
    from src.retention import load_settings, output_stats

    _require_maintenance_token(x_maintenance_token)
    try:
        stats = await asyncio.to_thread(output_stats, "./output")
        return JSONResponse(content={
            "settings": load_settings(_RETENTION_BASE),
            "stats": stats,
        })
    except Exception as e:
        logger.exception(e)
        return JSONResponse(status_code=500, content={"error": f"读取保留策略失败: {str(e)}"})


@app.post("/api/retention")
async def update_retention(request: dict, x_maintenance_token: Optional[str] = Header(default=None)):
    """更新 71 侧保留策略。"""
    from src.retention import save_settings

    _require_maintenance_token(x_maintenance_token)
    try:
        return JSONResponse(content={"ok": True, "settings": save_settings(_RETENTION_BASE, request)})
    except Exception as e:
        logger.exception(e)
        return JSONResponse(status_code=500, content={"error": f"保存保留策略失败: {str(e)}"})


@app.post("/api/maintenance/cleanup")
async def maintenance_cleanup(dry_run: bool = True, x_maintenance_token: Optional[str] = Header(default=None)):
    """手动触发一次生命周期清理（默认 dry-run）。"""
    from src.retention import run_cleanup

    _require_maintenance_token(x_maintenance_token)
    try:
        report = await asyncio.to_thread(run_cleanup, "./output", task_manager, _RETENTION_BASE, dry_run)
        return JSONResponse(content=report)
    except Exception as e:
        logger.exception(e)
        return JSONResponse(status_code=500, content={"error": f"清理失败: {str(e)}"})


@app.get("/api/tasks")
async def get_tasks():
    """获取所有任务状态"""
    try:
        return JSONResponse(content=task_manager.get_all_tasks())
    except Exception as e:
        logger.exception(e)
        return JSONResponse(
            status_code=500,
            content={"error": f"获取任务列表失败: {str(e)}"}
        )

@app.get("/api/task/{task_id}")
async def get_task_status(task_id: str):
    """获取特定任务的状态"""
    try:
        task = task_manager.get_task(task_id)
        if not task:
            return JSONResponse(
                status_code=404,
                content={"error": "任务不存在"}
            )
        queue_position = task_manager.get_queue_position(task_id)
        return JSONResponse(content=task.to_status_dict(queue_position))
    except Exception as e:
        logger.exception(e)
        return JSONResponse(
            status_code=500,
            content={"error": f"获取任务状态失败: {str(e)}"}
        )

@app.get("/api/task/{task_id}/markdown")
async def get_task_markdown(task_id: str):
    """获取特定任务的Markdown内容"""
    try:
        # 优先从任务管理器获取任务信息
        task = task_manager.get_task(task_id)
        task_info = None
        
        if task:
            task_info = {
                "filename": task.filename,
                "status": task.status,
                "result_path": task.result_path
            }
        else:
            # 如果任务管理器中找不到，从 file_list.json 中查找
            file_list = load_server_file_list()
            for file_info in file_list:
                if file_info.get("taskId") == task_id:
                    # 构造任务信息
                    task_info = {
                        "filename": file_info.get("name"),
                        "status": TaskStatus.COMPLETED if file_info.get("status") == "completed" else TaskStatus.PENDING,
                        "result_path": None  # 需要根据目录结构计算
                    }
                    break
        
        if not task_info:
            return JSONResponse(
                status_code=404,
                content={"error": "任务不存在"}
            )
        
        if task_info["status"] != TaskStatus.COMPLETED:
            return JSONResponse(
                status_code=400,
                content={"error": "任务尚未完成"}
            )
        
        # 如果没有 result_path，需要根据 taskId 计算
        result_path = task_info["result_path"]
        if not result_path:
            # 计算输出目录路径
            task_id_prefix = task_id.replace('-', '_')
            base_dir = os.path.abspath("./output")
            
            # 查找匹配的目录
            for item in os.listdir(base_dir):
                item_path = os.path.join(base_dir, item)
                if os.path.isdir(item_path) and item.startswith(task_id_prefix):
                    result_path = item_path
                    break
        
        # 获取Markdown内容
        md_content, txt_content = await load_task_markdown_content(task_info["filename"], result_path)
        
        return JSONResponse(content={
            "task_id": task_id,
            "filename": task_info["filename"],
            "md_content": md_content,
            "txt_content": txt_content,
            "status": task_info["status"].value
        })
    except Exception as e:
        logger.exception(e)
        return JSONResponse(
            status_code=500,
            content={"error": f"获取Markdown内容失败: {str(e)}"}
        )

@app.post("/api/start_background_processing")
async def start_background_processing(task_ids: List[str] = Form(...)):
    """启动后台处理任务"""
    try:
        # 启动后台处理
        asyncio.create_task(process_tasks_background(task_manager, task_ids))
        
        return JSONResponse(content={
            "message": f"已启动 {len(task_ids)} 个任务的后台处理，您可以关闭浏览器"
        })
        
    except Exception as e:
        logger.exception(e)
        return JSONResponse(
            status_code=500,
            content={"error": f"启动后台处理失败: {str(e)}"}
        )

@app.post("/api/queue/start")
async def start_queue():
    """启动任务队列"""
    try:
        task_manager.start_queue()
        # 启动队列工人（v0.9.0: 2 并发工人，任一任务完成即取下一个）
        task_manager._ensure_workers()
        
        return JSONResponse(content={
            "message": "任务队列已启动",
            "queue_status": task_manager.queue_status.value
        })
        
    except Exception as e:
        logger.exception(e)
        return JSONResponse(
            status_code=500,
            content={"error": f"启动队列失败: {str(e)}"}
        )

@app.post("/api/queue/stop")
async def stop_queue():
    """停止任务队列"""
    try:
        task_manager.stop_queue()
        
        return JSONResponse(content={
            "message": "任务队列已停止",
            "queue_status": task_manager.queue_status.value
        })
        
    except Exception as e:
        logger.exception(e)
        return JSONResponse(
            status_code=500,
            content={"error": f"停止队列失败: {str(e)}"}
        )

@app.get("/api/queue/status")
async def get_queue_status():
    """获取队列状态"""
    try:
        queued_tasks = task_manager.get_queue_tasks()
        
        return JSONResponse(content={
            "queue_status": task_manager.queue_status.value,
            "current_processing_task": task_manager.current_processing_task,
            "current_processing_tasks": list(task_manager.current_processing_tasks),  # v0.9.0 并发列表
            "max_concurrent": task_manager.max_concurrent_per_lane,
            "lane_processing": {  # v0.9.2 双道占用情况
                lane: sum(1 for tid in task_manager.current_processing_tasks
                          if (task_manager.tasks.get(tid) and task_manager.tasks[tid].origin == lane) or
                             (lane == "api" and task_manager.tasks.get(tid) and not task_manager.tasks[tid].origin))
                for lane in ("ui", "api")
            },
            "queued_tasks": queued_tasks,
            "queued_count": len(queued_tasks)
        })
        
    except Exception as e:
        logger.exception(e)
        return JSONResponse(
            status_code=500,
            content={"error": f"获取队列状态失败: {str(e)}"}
        )


@click.command(context_settings=dict(ignore_unknown_options=True, allow_extra_args=True))
@click.pass_context
@click.option(
    '--enable-sglang-engine',
    'sglang_engine_enable',
    type=bool,
    help="启用VLM引擎(vllm)后端（参数名沿用历史，内部固定走 vlm-engine）",
    default=True,
)
@click.option(
    '--max-convert-pages',
    'max_convert_pages',
    type=int,
    help="设置从PDF转换为Markdown的最大页数",
    default=1000,
)
@click.option(
    '--host',
    'host',
    type=str,
    help="设置服务器主机名",
    default='0.0.0.0',
)
@click.option(
    '--port',
    'port',
    type=int,
    help="设置服务器端口",
    default=7860,
)
def main(ctx, sglang_engine_enable, max_convert_pages, host, port, **kwargs):
    """启动MinerU Web界面"""
    kwargs.update(arg_parse(ctx))
    
    # 将配置参数存储到应用状态中
    app.state.config = kwargs
    app.state.max_convert_pages = max_convert_pages
    app.state.sglang_engine_enable = sglang_engine_enable
    
    if sglang_engine_enable and _should_preload_at_startup():
        try:
            print("正在初始化VLM引擎...")
            if MINERU_MAJOR >= 4:
                # 4.x：通过 control backend 的 get_vlm_predictor / ModelSingleton 预加载
                asyncio.run(control_service.backend.load_model(timeout=300))
                print("VLM引擎(vllm)初始化成功（4.x）")
            else:
                # 3.4.5：官方 preload_vlm_model（内部 get_vlm_engine 解析底层引擎名）
                from mineru.cli.vlm_preload import preload_vlm_model
                try:
                    # 控制面卸载优先用 vLLM sleep/wake，必须在引擎创建时开启
                    preload_vlm_model(model_kwargs={"enable_sleep_mode": True})
                    print("VLM引擎(vllm)初始化成功（sleep mode）")
                except Exception as sleep_exc:
                    logger.warning(f"enable_sleep_mode 预加载失败，回退普通预加载: {sleep_exc}")
                    preload_vlm_model()
                    print("VLM引擎(vllm)初始化成功")
            control_service.update_cached(
                gpu_mem_mb=control_service.backend.measure_gpu_mem_mb(auto_track=True),
                engine_present=True,
            )
            control_service.set_state("loaded")
        except Exception as e:
            control_service.set_state("error", str(e))
            logger.exception(e)
    elif MINERU_AVAILABLE:
        # 严格让卡：启动不预加载，等待网关拿到租约后 /control/load
        control_service.set_state("unloaded")
        print("控制面严格模式：启动不预加载，等待 /control/load")
    else:
        control_service.set_state("error", "mineru_unavailable")
    
    print(f"启动MinerU Web界面: http://{host}:{port}")
    print("界面功能:")
    print("- 多文件拖拽上传")
    print("- 实时转换状态显示")
    print("- 结果文件下载")
    print("- 输出目录管理")
    
    if not MINERU_AVAILABLE:
        print("注意: 使用简化版本，MinerU模块不可用")
    
    uvicorn.run(
        app,
        host=host,
        port=port,
        reload=False
    )

if __name__ == '__main__':
    main()
