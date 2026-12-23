"""MinerU 独立 WebUI（08:5560）。

前端只与本服务交互；文件先落在 08，提交 71、等待租约/加载、解析全部在
服务端后台进行，关闭浏览器不影响任务。
"""
from __future__ import annotations

import asyncio
import base64
import gzip
import hashlib
import hmac
import io
import json
import logging
import shutil
import stat
from contextlib import asynccontextmanager
import mimetypes
import os
import re
import secrets
import tempfile
import threading
import time
import uuid
import zipfile
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from starlette.background import BackgroundTask
from fastapi.staticfiles import StaticFiles
from loguru import logger

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("MINERU_UI_DATA", str(BASE_DIR / "data"))).resolve()
UPLOAD_DIR = DATA_DIR / "uploads"
STATE_FILE = DATA_DIR / "tasks.json"
SETTINGS_FILE = DATA_DIR / "settings.json"
DISMISSED_FILE = DATA_DIR / "dismissed.json"
DEFAULT_LOCAL_SETTINGS = {"local_task_days": 30}
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

MINERU_API = os.getenv("MINERU_API_URL", "http://192.168.0.71:5555").rstrip("/")
UI_VERSION = os.getenv("MINERU_UI_VERSION", "1.0.67")

# 08 统一认证（yz-login）：只保护 UI 根页面，现有 API 全部保持放行
YZ_LOGIN_URL = os.getenv("YZ_LOGIN_URL", "http://192.168.0.8").rstrip("/")
YZ_APP_ID = os.getenv("YZ_APP_ID", "15").strip() or "15"
YZ_APP_SECRET = os.getenv("YZ_APP_SECRET", "").strip()
SESSION_COOKIE = "mineru_ui_session"
SESSION_TTL_S = max(300, int(os.getenv("MINERU_UI_SESSION_TTL_S", str(12 * 3600))))
SESSION_SECRET = os.getenv("SESSION_SECRET", "").strip() or base64.urlsafe_b64encode(os.urandom(32)).decode()
# 禁止 httpx/httpcore 在日志中输出含 ticket/app_secret 查询参数的请求 URL
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _make_session_cookie(user: dict) -> str:
    """签发 HMAC 会话 Cookie：payload(b64).signature。"""
    payload = _b64e(json.dumps({
        "u": user.get("username"),
        "d": user.get("display_name") or user.get("username"),
        "admin": user.get("is_admin", 0),
        "exp": int(time.time()) + SESSION_TTL_S,
    }, ensure_ascii=False).encode())
    sig = hmac.new(SESSION_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def _verify_session_cookie(value: str) -> dict | None:
    """校验会话 Cookie，有效返回 {u, d, admin, exp}，否则 None。"""
    try:
        payload, sig = str(value or "").split(".", 1)
        expect = hmac.new(SESSION_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expect):
            return None
        data = json.loads(_b64d(payload))
        if not isinstance(data, dict) or float(data.get("exp", 0)) < time.time():
            return None
        return data
    except Exception:
        return None


def _yz_login_redirect_url() -> str:
    return f"{YZ_LOGIN_URL}/login?from=id:{YZ_APP_ID}"


def _yz_logout_redirect_url() -> str:
    return f"{YZ_LOGIN_URL}/logout?from=id:{YZ_APP_ID}"


async def _verify_yz_ticket(ticket: str) -> dict | None:
    """调用 yz-login /api/ticket/verify 校验一次性 ticket（5 分钟有效）。

    携带 app_id/app_secret 让 yz-login 校验票据所属应用必须是本应用（app 15），
    防止其它已注册应用的 ticket 被重放到本应用登录回调。
    """
    if not YZ_APP_SECRET:
        logger.error("YZ_APP_SECRET 未配置，拒绝 SSO ticket 校验（fail closed）")
        return None
    try:
        async with httpx.AsyncClient(timeout=8.0, follow_redirects=False, trust_env=False) as client:
            resp = await client.get(
                f"{YZ_LOGIN_URL}/api/ticket/verify",
                params={"ticket": ticket, "app_id": YZ_APP_ID, "app_secret": YZ_APP_SECRET},
            )
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict) and data.get("ok") is True:
                username = data.get("username")
                if not isinstance(username, str) or not username.strip():
                    logger.warning("yz-login ticket 校验响应缺少有效 username")
                    return None
                return data
            logger.warning("yz-login ticket 校验被拒绝")
        else:
            logger.warning(f"yz-login ticket 校验失败: HTTP {resp.status_code}")
    except Exception as exc:
        # 不记录异常文本/响应体，避免 httpx 异常消息携带含 app_secret 的 URL
        logger.error(f"yz-login ticket 校验异常: {type(exc).__name__}")
    return None
# 中心模式：经 Aster /ocr/mineru/* 按卡分发与对象索引；08 本地缓存全部结果
CENTER_MODE = os.getenv("MINERU_UI_CENTER_MODE", "0").strip().lower() in ("1", "true", "yes", "on")
ASTER_API_KEY = os.getenv("MINERU_ASTER_API_KEY", "").strip()
CENTER_OBJ_RE = re.compile(r"^obj_[0-9a-fA-F]{32}$")
CENTER_PAGE_LIMIT = 200
CENTER_META_TTL_S = float(os.getenv("MINERU_UI_CENTER_META_TTL_S", "5"))
CENTER_TERMINAL_DETAIL_TTL_S = max(CENTER_META_TTL_S, float(os.getenv("MINERU_UI_CENTER_TERMINAL_TTL_S", "300")))
CENTER_NEGATIVE_TTL_S = float(os.getenv("MINERU_UI_CENTER_NEGATIVE_TTL_S", "10"))
CENTER_LIST_DETAIL_MAX = max(0, int(os.getenv("MINERU_UI_CENTER_LIST_DETAIL_MAX", "50")))
INGEST_TOKEN = os.getenv("MINERU_UI_INGEST_TOKEN", "").strip()
INGEST_MAX_BYTES = max(0, int(os.getenv("MINERU_UI_INGEST_MAX_BYTES", "0")))  # 0=不限制
INGEST_MIN_FREE_BYTES = max(0, int(os.getenv("MINERU_UI_INGEST_MIN_FREE_BYTES", str(1024 ** 3))))
MAINTENANCE_TOKEN = os.getenv("MINERU_MAINTENANCE_TOKEN", "").strip()
ENGINE_KEYS = {"output_days", "output_max_gb", "failed_days", "task_days"}
LOCAL_RETENTION_INTERVAL_S = int(os.getenv("MINERU_UI_RETENTION_INTERVAL_S", "86400"))
EXTERNAL_ID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$|^[0-9a-fA-F]{32}$")
EXTERNAL_RESULTS_DIR = DATA_DIR / "external_results"
EXTERNAL_CACHE_FILE = DATA_DIR / "external_tasks.json"
EXTERNAL_CACHE_INTERVAL_S = float(os.getenv("MINERU_UI_EXTERNAL_CACHE_INTERVAL_S", "3"))
EXTERNAL_CACHE_MAX = max(1, int(os.getenv("MINERU_UI_EXTERNAL_CACHE_MAX", "500")))
EXTERNAL_ZIP_MAX_BYTES = max(0, int(os.getenv("MINERU_UI_EXTERNAL_ZIP_MAX_BYTES", "0")))  # 0=不限制
EXTERNAL_CACHE_MIN_FREE_BYTES = max(0, int(os.getenv("MINERU_UI_EXTERNAL_MIN_FREE_BYTES", str(1024 ** 3))))
EXTERNAL_CACHE_TTL_DAYS = max(1, int(os.getenv("MINERU_UI_EXTERNAL_CACHE_TTL_DAYS", "30")))
EXTERNAL_CACHE_RETRY_MAX_S = max(5.0, float(os.getenv("MINERU_UI_EXTERNAL_CACHE_RETRY_MAX_S", "300")))
SUBMIT_RETRIES = max(0, int(os.getenv("MINERU_UI_SUBMIT_RETRIES", "3")))


def _parse_submit_retry_delays(raw: str, count: int) -> tuple[float, ...]:
    """解析提交重试间隔（秒）；不足按最后一段补齐，配置非法时回落 10/20/30。"""
    if count <= 0:
        return ()
    values: list[float] = []
    for token in str(raw or "").split(","):
        token = token.strip()
        if not token:
            continue
        try:
            value = float(token)
        except ValueError:
            continue
        values.append(max(0.0, value))
    if not values:
        values = [10.0, 20.0, 30.0]
    while len(values) < count:
        values.append(values[-1])
    return tuple(values[:count])


SUBMIT_RETRY_DELAYS_S = _parse_submit_retry_delays(
    os.getenv("MINERU_UI_SUBMIT_RETRY_DELAYS_S", "10,20,30"), SUBMIT_RETRIES
)
# Aster 网关会先 unquote 再转发；中文/空格路径需二次编码才能安全穿过
QUOTE_TWICE = os.getenv("MINERU_API_QUOTE_TWICE", "1") == "1"
ALLOWED_TIERS = {"flash", "basic", "standard", "advanced"}
BATCH_MAX_TASKS = int(os.getenv("MINERU_UI_BATCH_MAX_TASKS", "200"))
TIMEOUT = httpx.Timeout(connect=5.0, read=320.0, write=900.0, pool=10.0)
ASSET_EXTS = {".json", ".md", ".txt", ".jpg", ".jpeg", ".png", ".bmp", ".webp", ".gif", ".tif", ".tiff"}
UPLOAD_EXTS = {".pdf", ".png", ".jpg", ".jpeg", ".bmp", ".webp", ".tif", ".tiff", ".gif"}
SOURCE_MEDIA = {
    ".pdf": "application/pdf",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".bmp": "image/bmp", ".webp": "image/webp", ".gif": "image/gif",
    ".tif": "image/tiff", ".tiff": "image/tiff",
}
SOURCE_RETENTION_DAYS = int(os.getenv("MINERU_UI_FAILED_RETENTION_DAYS", "7"))
ERROR_MESSAGES = {
    "source_missing": "源文件不存在",
    "upstream_rejected": "MinerU 拒绝了提交（服务端已记录详情）",
    "upstream_unreachable": "无法连接 MinerU（服务端已记录详情）",
    "upstream_timeout": "提交 MinerU 超时（可能已进入队列，请稍后在任务列表确认，勿重复提交）",
    "upstream_ambiguous": "上游网关异常，提交结果未知；请先确认任务列表，避免重复提交",
    "upstream_invalid_response": "MinerU 返回异常（未返回任务 id，请先确认任务列表再重试）",
    "submit_failed": "提交失败（服务端已记录详情）",
}

# 结果目录按任务缓存在内存里，避免每张图片都先查一次 71 任务状态
_RESULT_PATH_TTL = float(os.getenv("MINERU_UI_RESULT_PATH_TTL", "600"))
_result_path_cache: dict[str, tuple[str, float]] = {}
_result_path_inflight: dict[str, asyncio.Task] = {}

# 上游连接复用：图片/结果文件很多，逐请求建连会让点击文件明显变慢
_upstream_client: httpx.AsyncClient | None = None


def _upstream() -> httpx.AsyncClient:
    global _upstream_client
    if _upstream_client is None:
        _upstream_client = _client(
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=32),
        )
    return _upstream_client


async def _close_upstream() -> None:
    global _upstream_client
    if _upstream_client is not None:
        await _upstream_client.aclose()
        _upstream_client = None


def _is_center_obj_id(task_id: object) -> bool:
    return isinstance(task_id, str) and bool(CENTER_OBJ_RE.match(task_id))


def _is_store_id(task_id: object) -> bool:
    """持久化缓存/隐藏列表可接受的 ID：旧 UUID/32hex + 中心 obj_<32hex>。"""
    return isinstance(task_id, str) and bool(
        EXTERNAL_ID_RE.match(task_id) or CENTER_OBJ_RE.match(task_id)
    )


def _valid_external_id(task_id: object) -> bool:
    """外部任务 API 参数校验：旧模式只认 UUID，中心模式额外接受 obj_<32hex>。"""
    if not isinstance(task_id, str):
        return False
    if EXTERNAL_ID_RE.match(task_id):
        return True
    return bool(CENTER_MODE and CENTER_OBJ_RE.match(task_id))


def _auth_headers() -> dict[str, str]:
    if CENTER_MODE and ASTER_API_KEY:
        return {"X-Api-Key": ASTER_API_KEY}
    return {}


def _client(timeout=None, **kwargs) -> httpx.AsyncClient:
    """统一上游 HTTP 客户端：中心模式注入 Aster API Key，禁止跟随重定向。"""
    headers = dict(kwargs.pop("headers", {}) or {})
    headers.update(_auth_headers())
    return httpx.AsyncClient(
        timeout=timeout if timeout is not None else TIMEOUT,
        headers=headers,
        follow_redirects=False,
        **kwargs,
    )


def _clear_result_path_cache() -> None:
    _result_path_cache.clear()
    _result_path_inflight.clear()


async def _fetch_result_rel(task_id: str) -> str:
    status = await _merged_status(task_id)
    rel = _rel_output_path(status.get("result_path") or "")
    if rel:
        _result_path_cache[task_id] = (rel, time.monotonic() + _RESULT_PATH_TTL)
    return rel


async def _result_rel_for(task_id: str) -> str:
    """带 TTL 的结果目录相对路径；任务结束时结果目录不会变，可安全缓存。"""
    now = time.monotonic()
    hit = _result_path_cache.get(task_id)
    if hit and hit[1] > now:
        return hit[0]
    # 同一任务的并发图片请求共享一次状态查询，避免首屏同时打 20 次 71
    task = _result_path_inflight.get(task_id)
    if task is None:
        task = asyncio.create_task(_fetch_result_rel(task_id))
        _result_path_inflight[task_id] = task
        task.add_done_callback(lambda _t, key=task_id: _result_path_inflight.pop(key, None))
    return await task


def _asset_headers() -> dict[str, str]:
    # 同一任务的结果文件不会原地变化（task id 唯一），可让浏览器长期缓存；
    # 用 private 避免公司代理/共享缓存留存文档内容
    return {
        "Cache-Control": "private, max-age=604800, immutable",
        "X-Content-Type-Options": "nosniff",
        "Vary": "Accept-Encoding",
    }


def _accepts_gzip(accept_encoding: str) -> bool:
    """解析 q 值；显式 gzip;q=0 视为拒绝，不能用子串判断。"""
    for part in (accept_encoding or "").lower().split(","):
        token, _, params = part.strip().partition(";")
        if token.strip() not in ("gzip", "x-gzip"):
            continue
        q = 1.0
        for param in params.split(";"):
            key, _, value = param.strip().partition("=")
            if key.strip() == "q":
                try:
                    q = float(value)
                except ValueError:
                    q = 0.0
        return q > 0
    return False


_GZIP_MAX_BYTES = int(os.getenv("MINERU_UI_GZIP_MAX_BYTES", str(4 * 1024**2)))


async def _maybe_gzip(content: bytes, media_type: str, accept_encoding: str) -> tuple[bytes, dict[str, str]]:
    """只压缩 JSON/文本类响应；图片、PDF 已是压缩格式，跳过。

    超过上限的中大文件直接不压缩，且压缩放到线程里，避免阻塞事件循环。
    """
    compressible = media_type.startswith("application/json") or media_type.startswith("text/")
    if compressible and 1024 <= len(content) <= _GZIP_MAX_BYTES and _accepts_gzip(accept_encoding):
        packed = await asyncio.to_thread(gzip.compress, content, compresslevel=5)
        return packed, {"Content-Encoding": "gzip"}
    return content, {}


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    _ensure_worker()
    retention_task = asyncio.create_task(_local_retention_loop())
    external_cache_task = asyncio.create_task(_external_cache_loop())
    now = time.time()
    retention = SOURCE_RETENTION_DAYS * 86400
    for local_id in list(STATE.keys()):
        meta = STATE[local_id]
        if not meta.get("upstream_id") and meta.get("phase") in ("uploaded", "submitting"):
            meta["phase"] = "uploaded"
            meta["submit_attempts"] = 0
            meta["last_submit_error"] = ""
            meta["next_retry_at"] = None
            _save_state()
            _enqueue(local_id)
        elif meta.get("phase") == "error" and now - float(meta.get("created_at") or now) > retention:
            src = Path(meta.get("source") or "")
            src.unlink(missing_ok=True)
            STATE.pop(local_id, None)
    _save_state()
    yield
    external_cache_task.cancel()
    await asyncio.gather(external_cache_task, return_exceptions=True)
    timers = list(_submit_retry_timers.values())
    for timer in timers:
        timer.cancel()
    if timers:
        await asyncio.gather(*timers, return_exceptions=True)
    _submit_retry_timers.clear()
    await _close_upstream()


app = FastAPI(title="MinerU UI", version=UI_VERSION, lifespan=_lifespan)

@app.middleware("http")
async def _guard_ingest_auth(request: Request, call_next):
    """内部 ingest 接口在解析 multipart/读请求体之前先校验令牌（拒绝未鉴权大文件占磁盘）。"""
    if request.url.path == "/internal/ingest/task":
        if not INGEST_TOKEN:
            return Response(content=json.dumps({"detail": "ingest 未配置"}), media_type="application/json", status_code=503)
        got = request.headers.get("x-ingest-token") or ""
        if not got or not secrets.compare_digest(got, INGEST_TOKEN):
            return Response(content=json.dumps({"detail": "unauthorized"}), media_type="application/json", status_code=401)
    return await call_next(request)


@app.middleware("http")
async def _no_store_ui_assets(request, call_next):
    """UI 资源禁止缓存，避免部署后新旧 HTML/CSS/JS 混用。"""
    response = await call_next(request)
    if request.url.path == "/" or request.url.path in (
        "/static/app.js", "/static/style.css", "/static/index.html"
    ):
        response.headers["Cache-Control"] = "no-store, max-age=0"
    return response

_state_lock = threading.Lock()
_submit_queue: asyncio.Queue | None = None
_worker_task: asyncio.Task | None = None


def _normalize_entry(local_id: str, meta: dict) -> dict:
    """兼容旧版：旧记录以 71 task id 为 key，没有 phase/upstream_id。"""
    meta = dict(meta or {})
    meta.setdefault("id", local_id)
    if "upstream_id" not in meta:
        if meta.get("phase") is None:
            # 旧版记录：key 就是 71 的 task id，视为已提交
            meta["upstream_id"] = local_id
            meta["phase"] = "submitted"
        else:
            meta["upstream_id"] = None
    meta.setdefault("phase", "submitted" if meta.get("upstream_id") else "uploaded")
    meta.setdefault("error", "")
    return meta


def _load_state() -> dict:
    try:
        raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        raw = {}
    return {key: _normalize_entry(key, value) for key, value in raw.items()}


STATE: dict = _load_state()


def _load_dismissed() -> set[str]:
    """本 UI 中已清除的外部 API 任务 id（仅隐藏，不删引擎侧记录）。"""
    try:
        raw = json.loads(DISMISSED_FILE.read_text(encoding="utf-8"))
    except Exception:
        return set()
    if not isinstance(raw, list):
        return set()
    return {item for item in raw if _is_store_id(item)}


DISMISSED: set[str] = _load_dismissed()


def _save_state() -> None:
    with _state_lock:
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(STATE, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(STATE_FILE)


def _save_dismissed() -> None:
    with _state_lock:
        tmp = DISMISSED_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(sorted(DISMISSED), ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(DISMISSED_FILE)


MAX_DISMISSED = 5000


def _dismiss_upstream(task_id: str) -> None:
    """把外部任务 id 记入本 UI 的隐藏列表（有上限，防止状态文件无限增长）。"""
    if not task_id or not _is_store_id(task_id):
        return
    if task_id in DISMISSED:
        return
    while len(DISMISSED) >= MAX_DISMISSED:
        DISMISSED.pop()
    DISMISSED.add(task_id)
    _save_dismissed()


def _load_external_cache() -> dict:
    try:
        raw = json.loads(EXTERNAL_CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for tid, meta in raw.items():
        if _is_store_id(tid) and isinstance(meta, dict):
            out[tid] = meta
    return out


EXTERNAL_CACHE: dict = _load_external_cache()
_ZIP_OBJECT_IDS: dict[str, str] = {}  # 中心模式：任务全局 ID → zip 对象 ID
_CENTER_DETAIL_CACHE: dict[str, tuple[float, dict | None]] = {}
_CENTER_NEGATIVE_CACHE: dict[str, float] = {}
_CACHE_LOCKS: dict[str, asyncio.Lock] = {}
_external_lock = threading.RLock()


def _save_external_cache() -> None:
    with _external_lock:
        tmp = EXTERNAL_CACHE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(EXTERNAL_CACHE, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(EXTERNAL_CACHE_FILE)


def _remove_external_cache(task_id: str) -> None:
    """删除本 UI 本地缓存的外部任务结果（不触碰引擎侧数据）。"""
    with _external_lock:
        EXTERNAL_CACHE.pop(task_id, None)
        _ZIP_OBJECT_IDS.pop(task_id, None)
    shutil.rmtree(EXTERNAL_RESULTS_DIR / task_id, ignore_errors=True)
    try:
        _save_external_cache()
    except Exception:
        pass


def _cached_result_info(task_id: str) -> tuple[Path, str] | None:
    meta = EXTERNAL_CACHE.get(task_id)
    if not isinstance(meta, dict):
        return None
    rel = str(meta.get("cached_rel") or "")
    if not rel or rel.startswith("/") or ".." in Path(rel).parts:
        return None
    root = EXTERNAL_RESULTS_DIR / task_id / rel
    try:
        root.resolve().relative_to((EXTERNAL_RESULTS_DIR / task_id).resolve())
    except (ValueError, OSError):
        return None
    if root.is_dir():
        return root, rel
    return None


def _source_file_in_root(root: Path) -> Path | None:
    """在 root/source 下查找源文件；解析符号链接并强制包含在 source 目录内。"""
    try:
        root_resolved = root.resolve()
        src_dir = (root_resolved / "source").resolve()
        src_dir.relative_to(root_resolved)
    except (OSError, ValueError):
        return None
    if not src_dir.is_dir():
        return None
    candidates = []
    try:
        for item in src_dir.iterdir():
            if not item.is_file() or item.suffix.lower() not in UPLOAD_EXTS:
                continue
            try:
                resolved = item.resolve()
                resolved.relative_to(src_dir)
            except (OSError, ValueError):
                continue
            candidates.append(resolved)
    except OSError:
        return None
    return sorted(candidates)[0] if candidates else None


def _cached_source_info(task_id: str) -> Path | None:
    info = _cached_result_info(task_id)
    if not info:
        return None
    root, _rel = info
    return _source_file_in_root(root)


def _disk_free_bytes(path: Path) -> int:
    try:
        return int(shutil.disk_usage(str(path)).free)
    except Exception:
        return -1


def _extract_zip_safely(zip_source, dest: Path, allowed_prefix: str | None = None) -> bool:
    dest_root = dest.resolve()
    total = 0
    last_disk_check = 0
    try:
        zf_obj = zipfile.ZipFile(zip_source) if isinstance(zip_source, (str, Path)) else zipfile.ZipFile(io.BytesIO(zip_source))
        with zf_obj as zf:
            for info in zf.infolist():
                name = info.filename
                if not name or name.startswith("/") or "\\" in name:
                    return False
                if allowed_prefix:
                    norm = name.rstrip("/")
                    if norm != allowed_prefix and not norm.startswith(allowed_prefix + "/"):
                        return False
                parts = Path(name).parts
                if any(part in ("", "..") for part in parts):
                    return False
                if stat.S_ISLNK(info.external_attr >> 16):
                    # 不允许缓存目录出现符号链接
                    return False
                target = (dest / name).resolve()
                try:
                    target.relative_to(dest_root)
                except ValueError:
                    return False
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, open(target, "wb") as out:
                    while True:
                        chunk = src.read(1024 * 1024)
                        if not chunk:
                            break
                        total += len(chunk)
                        if EXTERNAL_ZIP_MAX_BYTES > 0 and total > EXTERNAL_ZIP_MAX_BYTES:
                            return False
                        # 防 zip 炸弹/磁盘耗尽：按实际写入字节计量并保留磁盘空间
                        if total - last_disk_check >= 16 * 1024 * 1024:
                            last_disk_check = total
                            free = _disk_free_bytes(dest_root)
                            if free < 0 or free <= EXTERNAL_CACHE_MIN_FREE_BYTES + len(chunk):
                                return False
                        out.write(chunk)
                free = _disk_free_bytes(dest_root)
                if free < 0 or free <= EXTERNAL_CACHE_MIN_FREE_BYTES:
                    return False
    except Exception:
        return False
    return True


def _zip_download_url(task_id: str, zip_object_id: str | None = None) -> str:
    oid = zip_object_id or _ZIP_OBJECT_IDS.get(task_id)
    if CENTER_MODE and oid:
        return f"{MINERU_API}/api/download_zip?object_id={quote(oid, safe='')}"
    return f"{MINERU_API}/api/download_zip?task_id={quote(task_id, safe='')}"


async def _download_external_zip_to_file(task_id: str, dest: Path) -> bool:
    """流式下载结果 ZIP 到本地临时文件（默认不限制大小，保留磁盘余量并避免占用内存）。"""
    url = _zip_download_url(task_id)
    limit = EXTERNAL_ZIP_MAX_BYTES
    total = 0
    last_disk_check = 0
    try:
        async with _client(timeout=httpx.Timeout(120.0, connect=10.0)) as client:
            async with client.stream("GET", url) as r:
                if r.status_code != 200:
                    return False
                with open(dest, "wb") as out:
                    async for chunk in r.aiter_bytes():
                        total += len(chunk)
                        if limit > 0 and total > limit:
                            return False
                        if total - last_disk_check >= 16 * 1024 * 1024:
                            last_disk_check = total
                            free = _disk_free_bytes(dest.parent)
                            if free < 0 or free <= EXTERNAL_CACHE_MIN_FREE_BYTES + len(chunk):
                                return False
                        out.write(chunk)
    except Exception:
        return False
    if total <= 0:
        return False
    free = _disk_free_bytes(dest.parent)
    return free >= 0 and free > EXTERNAL_CACHE_MIN_FREE_BYTES


def _prune_external_cache(now: float | None = None) -> int:
    """按 TTL 与数量上限清理 08 本地外部任务结果缓存；返回清理条数。"""
    current = time.time() if now is None else now
    cutoff = current - EXTERNAL_CACHE_TTL_DAYS * 86400
    removed = 0
    for tid, meta in list(EXTERNAL_CACHE.items()):
        if isinstance(meta, dict) and meta.get("ingested"):
            continue  # 控制器推送的权威任务数据不自动淘汰，删除由 /api/task/{id} 手动执行
        cached_at = float(meta.get("cached_at") or 0)
        if cached_at <= 0 or cached_at < cutoff:
            EXTERNAL_CACHE.pop(tid, None)
            _ZIP_OBJECT_IDS.pop(tid, None)
            shutil.rmtree(EXTERNAL_RESULTS_DIR / tid, ignore_errors=True)
            removed += 1
    prunable = [(tid, meta) for tid, meta in EXTERNAL_CACHE.items()
                if not (isinstance(meta, dict) and meta.get("ingested"))]
    if len(prunable) > EXTERNAL_CACHE_MAX:
        items = sorted(prunable, key=lambda kv: float(kv[1].get("cached_at") or 0))
        for tid, _meta in items[: len(items) - EXTERNAL_CACHE_MAX]:
            EXTERNAL_CACHE.pop(tid, None)
            _ZIP_OBJECT_IDS.pop(tid, None)
            shutil.rmtree(EXTERNAL_RESULTS_DIR / tid, ignore_errors=True)
            removed += 1
    if removed:
        try:
            _save_external_cache()
        except Exception:
            pass
    return removed


async def _cache_external_task(task: dict, external: bool = True) -> bool:
    """把任务的结果 ZIP 缓存到 08 本地，供后续查看/下载与持久列表。"""
    tid = task.get("task_id")
    if not _is_store_id(tid):
        return False
    if tid in DISMISSED or tid in STATE:
        return False
    center = task.get("_center") if isinstance(task.get("_center"), dict) else {}
    zip_oid = str(center.get("zip_object_id") or task.get("zip_object_id") or "")
    if CENTER_MODE:
        if not zip_oid:
            return False
        _ZIP_OBJECT_IDS[tid] = zip_oid
    rel = _rel_output_path(task.get("result_path") or "")
    if not rel or rel.startswith("/") or ".." in Path(rel).parts:
        return False
    dest = EXTERNAL_RESULTS_DIR / tid
    if (dest / rel).is_dir() and tid in EXTERNAL_CACHE:
        return True
    EXTERNAL_RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    tmp_zip = EXTERNAL_RESULTS_DIR / f".tmpzip-{tid}-{uuid.uuid4().hex}"
    tmp = EXTERNAL_RESULTS_DIR / f".tmp-{tid}-{uuid.uuid4().hex}"
    try:
        if not await _download_external_zip_to_file(tid, tmp_zip):
            return False
        tmp.mkdir(parents=True, exist_ok=False)
        if not _extract_zip_safely(tmp_zip, tmp, allowed_prefix=rel):
            return False
        if not (tmp / rel).is_dir():
            # 上游 ZIP 结构可能与 result_path 不一致时不缓存，避免产生坏预览
            return False
        source_available = _source_file_in_root(tmp / rel) is not None
        meta = dict(task)
        meta.update({
            "task_id": tid,
            "external": bool(external),
            "source_available": source_available,
            "status": "completed",
            "result_cached": True,
            "cached_rel": rel,
            "result_path": f"./output/{rel}",
            "cached_at": time.time(),
        })
        if zip_oid:
            meta["zip_object_id"] = zip_oid
        with _external_lock:
            if tid in DISMISSED or (external and tid in STATE):
                shutil.rmtree(tmp, ignore_errors=True)
                shutil.rmtree(dest, ignore_errors=True)
                return False
            if dest.exists():
                shutil.rmtree(dest, ignore_errors=True)
            tmp.rename(dest)
            EXTERNAL_CACHE[tid] = meta
            _prune_external_cache()
        _save_external_cache()
        return True
    finally:
        if tmp_zip.exists():
            tmp_zip.unlink(missing_ok=True)
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)


_EXTERNAL_CACHE_FAILURES: dict[str, dict] = {}


def _center_task_gid(item: dict) -> str:
    gid = item.get("object_id") or item.get("task_id") or item.get("id")
    return gid if isinstance(gid, str) else ""


async def _fetch_center_task_list(client: httpx.AsyncClient) -> list[dict]:
    """分页拉取中心对象聚合任务列表（按当前 Key owner 过滤）。"""
    tasks: list[dict] = []
    offset = 0
    for _ in range(100):
        r = await client.get(
            f"{MINERU_API}/api/tasks",
            params={"limit": CENTER_PAGE_LIMIT, "offset": offset},
        )
        if r.status_code == 401:
            raise HTTPException(status_code=401, detail="Aster 鉴权失败：请检查 MINERU_ASTER_API_KEY")
        if r.status_code != 200:
            raise RuntimeError(f"center_tasks_http_{r.status_code}")
        data = r.json()
        if not isinstance(data, dict):
            raise RuntimeError("center_tasks_invalid")
        batch = data.get("tasks")
        if not isinstance(batch, list):
            batch = []
        for it in batch:
            if isinstance(it, dict):
                tasks.append(it)
        try:
            total = int(data.get("total"))
        except (TypeError, ValueError):
            total = offset + len(batch)
        offset += len(batch)
        if not batch or offset >= total or len(tasks) >= 10000:
            break
    return tasks


async def _fetch_center_detail(client: httpx.AsyncClient, task_id: str) -> dict | None:
    try:
        r = await client.get(f"{MINERU_API}/api/task/{quote(task_id, safe='')}")
    except Exception:
        return None
    if r.status_code == 401:
        raise HTTPException(status_code=401, detail="Aster 鉴权失败：请检查 MINERU_ASTER_API_KEY")
    if r.status_code != 200:
        return None
    try:
        data = r.json()
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _record_center_negative(task_id: str) -> None:
    now = time.monotonic()
    if len(_CENTER_NEGATIVE_CACHE) > 2000:
        for key in list(_CENTER_NEGATIVE_CACHE.keys())[:1000]:
            _CENTER_NEGATIVE_CACHE.pop(key, None)
    _CENTER_NEGATIVE_CACHE[task_id] = now + CENTER_NEGATIVE_TTL_S


def _center_negative_hit(task_id: str) -> bool:
    until = _CENTER_NEGATIVE_CACHE.get(task_id)
    if until is None:
        return False
    if time.monotonic() >= until:
        _CENTER_NEGATIVE_CACHE.pop(task_id, None)
        return False
    return True


async def _center_detail_cached(client: httpx.AsyncClient, task_id: str) -> dict | None:
    now = time.monotonic()
    hit = _CENTER_DETAIL_CACHE.get(task_id)
    if hit and hit[0] > now:
        return hit[1]
    if _center_negative_hit(task_id):
        return None
    data = await _fetch_center_detail(client, task_id)
    if data is None:
        _record_center_negative(task_id)
        _CENTER_DETAIL_CACHE[task_id] = (now + CENTER_NEGATIVE_TTL_S, None)
    else:
        status = str(data.get("status") or "").lower()
        ttl = CENTER_TERMINAL_DETAIL_TTL_S if status in ("completed", "failed") else CENTER_META_TTL_S
        _CENTER_DETAIL_CACHE[task_id] = (now + ttl, data)
    if len(_CENTER_DETAIL_CACHE) > 2000:
        for key in list(_CENTER_DETAIL_CACHE.keys())[:1000]:
            _CENTER_DETAIL_CACHE.pop(key, None)
    return data


def _find_state_by_upstream(upstream: str) -> tuple[str | None, dict | None]:
    for local_id, meta in STATE.items():
        if meta.get("upstream_id") == upstream:
            return local_id, meta
    return None, None


def _cache_target_id(task_id: str) -> str:
    if task_id in STATE:
        return str(STATE[task_id].get("upstream_id") or "")
    return task_id if _is_store_id(task_id) else ""


async def _ensure_cache_for_task(task_id: str) -> str | None:
    """中心模式按需把任务结果缓存到 08 本地；返回缓存 key（全局任务 ID）。"""
    if not CENTER_MODE:
        return None
    target = _cache_target_id(task_id)
    if not target:
        return None
    if _is_dismissed_task(task_id) or target in DISMISSED:
        return None
    if target in EXTERNAL_CACHE and _cached_result_info(target):
        return target
    if _center_negative_hit(target):
        return None
    lock = _CACHE_LOCKS.get(target)
    if lock is None:
        lock = asyncio.Lock()
        _CACHE_LOCKS[target] = lock
    try:
        async with lock:
            if _is_dismissed_task(task_id) or target in DISMISSED:
                return None
            if target in EXTERNAL_CACHE and _cached_result_info(target):
                return target
            local_id = task_id if task_id in STATE else None
            local_meta = STATE.get(local_id) if local_id else None
            if local_id is None:
                local_id, local_meta = _find_state_by_upstream(target)
            try:
                async with _client(timeout=httpx.Timeout(15.0)) as client:
                    detail = await _fetch_center_detail(client, target)
            except HTTPException:
                raise
            except Exception:
                detail = None
            if not isinstance(detail, dict):
                _record_center_negative(target)
                return None
            task = dict(detail)
            task["task_id"] = target
            task["status"] = "completed"
            task["external"] = local_id is None
            if local_meta is not None:
                task["filename"] = local_meta.get("filename") or task.get("filename")
                task["size"] = local_meta.get("size")
            if not _rel_output_path(task.get("result_path") or ""):
                _record_center_negative(target)
                return None
            ok = await _cache_external_task(task, external=(local_id is None))
            if not ok:
                _record_center_negative(target)
            return target if ok else None
    finally:
        if not lock.locked() and not getattr(lock, "_waiters", None):
            if _CACHE_LOCKS.get(target) is lock:
                _CACHE_LOCKS.pop(target, None)


async def _center_cache_once(client: httpx.AsyncClient) -> None:
    remote = await _fetch_center_task_list(client)
    state_by_upstream = {
        m.get("upstream_id"): (lid, m)
        for lid, m in STATE.items()
        if m.get("upstream_id")
    }
    for item in remote:
        gid = _center_task_gid(item)
        if not gid or not _is_store_id(gid) or gid in DISMISSED:
            continue
        if str(item.get("status") or "").lower() != "completed":
            continue
        local = state_by_upstream.get(gid)
        external_flag = local is None
        if gid in EXTERNAL_CACHE and _cached_result_info(gid):
            _EXTERNAL_CACHE_FAILURES.pop(gid, None)
            continue
        detail = await _center_detail_cached(client, gid)
        if not isinstance(detail, dict):
            sig = f"{gid}:nodetail"
            failure = _EXTERNAL_CACHE_FAILURES.get(gid)
            if not (failure and failure.get("sig") == sig and time.monotonic() < failure.get("next_try", 0)):
                attempts = (failure.get("attempts", 0) + 1) if failure and failure.get("sig") == sig else 1
                delay = min(EXTERNAL_CACHE_RETRY_MAX_S, 2.0 ** min(attempts, 10))
                _EXTERNAL_CACHE_FAILURES[gid] = {
                    "sig": sig, "attempts": attempts, "next_try": time.monotonic() + delay,
                }
            continue
        rel = _rel_output_path(detail.get("result_path") or "")
        center = detail.get("_center") if isinstance(detail.get("_center"), dict) else {}
        if not rel or not center.get("zip_object_id"):
            sig = f"{gid}:nozip"
        else:
            sig = f"{gid}:{rel}"
        failure = _EXTERNAL_CACHE_FAILURES.get(gid)
        if failure and failure.get("sig") == sig and time.monotonic() < failure.get("next_try", 0):
            continue
        if sig.endswith(":nozip"):
            attempts = (failure.get("attempts", 0) + 1) if failure and failure.get("sig") == sig else 1
            delay = min(EXTERNAL_CACHE_RETRY_MAX_S, 2.0 ** min(attempts, 10))
            _EXTERNAL_CACHE_FAILURES[gid] = {
                "sig": sig, "attempts": attempts, "next_try": time.monotonic() + delay,
            }
            continue
        task = dict(detail)
        task["task_id"] = gid
        task["status"] = "completed"
        task["external"] = external_flag
        task["_center"] = center
        if local:
            _lid, lmeta = local
            task["filename"] = lmeta.get("filename") or task.get("filename")
            task["size"] = lmeta.get("size")
        ok = await _cache_external_task(task, external=external_flag)
        if ok:
            _EXTERNAL_CACHE_FAILURES.pop(gid, None)
        else:
            attempts = (failure.get("attempts", 0) + 1) if failure and failure.get("sig") == sig else 1
            delay = min(EXTERNAL_CACHE_RETRY_MAX_S, 2.0 ** min(attempts, 10))
            _EXTERNAL_CACHE_FAILURES[gid] = {
                "sig": sig, "attempts": attempts, "next_try": time.monotonic() + delay,
            }


async def _external_cache_loop() -> None:
    await asyncio.sleep(min(2.0, max(0.5, EXTERNAL_CACHE_INTERVAL_S)))
    while True:
        try:
            if CENTER_MODE:
                async with _client(timeout=httpx.Timeout(15.0)) as client:
                    await _center_cache_once(client)
            else:
                async with _client(timeout=httpx.Timeout(10.0)) as client:
                    r = await client.get(f"{MINERU_API}/api/tasks")
                    remote = r.json() if r.status_code == 200 else []
                if isinstance(remote, list):
                    known = {m.get("upstream_id") for m in STATE.values() if m.get("upstream_id")}
                    seen_tids = set()
                    for task in remote:
                        if not isinstance(task, dict):
                            continue
                        tid = task.get("task_id")
                        if not isinstance(tid, str) or not EXTERNAL_ID_RE.match(tid):
                            continue
                        if tid in known or tid in DISMISSED:
                            continue
                        if str(task.get("status") or "").lower() != "completed":
                            continue
                        result_path = task.get("result_path")
                        if not result_path:
                            continue
                        rel = _rel_output_path(result_path)
                        if not rel:
                            continue
                        seen_tids.add(tid)
                        if tid in EXTERNAL_CACHE and (EXTERNAL_RESULTS_DIR / tid / rel).is_dir():
                            _EXTERNAL_CACHE_FAILURES.pop(tid, None)
                            continue
                        sig = f"{result_path}"
                        failure = _EXTERNAL_CACHE_FAILURES.get(tid)
                        if failure and failure.get("sig") == sig and time.monotonic() < failure.get("next_try", 0):
                            continue
                        ok = await _cache_external_task(task)
                        if ok:
                            _EXTERNAL_CACHE_FAILURES.pop(tid, None)
                        else:
                            attempts = (failure.get("attempts", 0) + 1) if failure and failure.get("sig") == sig else 1
                            delay = min(EXTERNAL_CACHE_RETRY_MAX_S, 2.0 ** min(attempts, 10))
                            _EXTERNAL_CACHE_FAILURES[tid] = {
                                "sig": sig, "attempts": attempts, "next_try": time.monotonic() + delay,
                            }
                    for tid in list(_EXTERNAL_CACHE_FAILURES.keys()):
                        if tid not in seen_tids:
                            _EXTERNAL_CACHE_FAILURES.pop(tid, None)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        await asyncio.sleep(EXTERNAL_CACHE_INTERVAL_S)


def _zip_cached_result(task_id: str) -> bytes:
    root = EXTERNAL_RESULTS_DIR / task_id
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(root.rglob("*")):
            if path.is_file():
                zf.write(path, path.relative_to(root).as_posix())
    return buf.getvalue()


def _write_cached_zip_to_file(root: Path, dest_path: str) -> None:
    with zipfile.ZipFile(dest_path, "w", zipfile.ZIP_DEFLATED) as zf:
        if not root.is_dir():
            return
        for path in sorted(root.rglob("*")):
            if path.is_file() and not path.is_symlink():
                zf.write(path, path.relative_to(root).as_posix())


async def _cached_zip_file_response(cache_id: str) -> FileResponse:
    """把 08 本地缓存结果打成流式临时 ZIP 返回（不整体读入内存）。"""
    tmp = tempfile.NamedTemporaryFile(prefix="mineru-result-", suffix=".zip", delete=False)
    tmp_path = tmp.name
    tmp.close()
    try:
        await asyncio.to_thread(_write_cached_zip_to_file, EXTERNAL_RESULTS_DIR / cache_id, tmp_path)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise
    return FileResponse(
        tmp_path,
        media_type="application/zip",
        filename=f"mineru-{cache_id}.zip",
        background=BackgroundTask(lambda p=tmp_path: os.path.exists(p) and os.unlink(p)),
    )


def _is_dismissed_task(task_id: str) -> bool:
    if task_id in DISMISSED:
        return True
    meta = STATE.get(task_id)
    return bool(meta and meta.get("upstream_id") in DISMISSED)


def _reject_dismissed(task_id: str) -> None:
    if _is_dismissed_task(task_id):
        raise HTTPException(status_code=404, detail="任务不存在")


def _cached_root_and_meta(task_id: str) -> tuple[Path, str, dict] | None:
    """按任务（本机/外部）找 08 本地缓存结果目录；本机任务用 upstream_id 查缓存。"""
    if _is_dismissed_task(task_id):
        return None
    if task_id in STATE:
        cache_id = str(STATE.get(task_id, {}).get("upstream_id") or "")
    else:
        cache_id = task_id
    if not cache_id:
        return None
    info = _cached_result_info(cache_id)
    if info is None:
        return None
    root, rel = info
    meta = EXTERNAL_CACHE.get(cache_id)
    meta = dict(meta) if isinstance(meta, dict) else {}
    local = STATE.get(task_id)
    if local and local.get("filename"):
        meta.setdefault("filename", local.get("filename"))
    return root, rel, meta


def _public_result_path(data: dict) -> dict:
    if isinstance(data, dict) and data.get("result_path"):
        data["result_path"] = _rel_output_path(data["result_path"])
    return data


def _rel_output_path(result_path: str) -> str:
    rel = str(result_path or "")
    for prefix in ("./output/", "/app/output/", "output/"):
        if rel.startswith(prefix):
            rel = rel[len(prefix):]
            break
    return rel.strip("/")


def _upstream_id(local_id: str) -> str | None:
    meta = STATE.get(local_id) or {}
    return meta.get("upstream_id") or None


def _phase_status(meta: dict) -> tuple[str, str, str]:
    """本地阶段 → (status, 文案, 提示)。"""
    phase = meta.get("phase") or "uploaded"
    if phase == "uploaded":
        return "uploaded", "待提交", "文件已上传到 08，后台即将提交 71"
    if phase == "submitting":
        if meta.get("next_retry_at"):
            attempts = int(meta.get("submit_attempts") or 1)
            return "waiting", "等待重试", f"提交暂时失败，稍后自动重试（已尝试 {attempts} 次）"
        return "waiting", "等待 GPU 租约", "后台正在等待 Aster 租约/模型加载，可关闭浏览器"
    if phase == "error":
        code = meta.get("error") or "submit_failed"
        return "failed", "提交失败", ERROR_MESSAGES.get(code, ERROR_MESSAGES["submit_failed"])
    return "queued", "已提交", "已提交到 MinerU，等待解析"


async def _ensure_queue_running(client: httpx.AsyncClient) -> None:
    try:
        r = await client.get(f"{MINERU_API}/api/queue/status")
        if r.status_code == 200 and r.json().get("queue_status") != "running":
            await client.post(f"{MINERU_API}/api/queue/start")
    except Exception:
        pass


_submit_retry_timers: dict[str, asyncio.Task] = {}
_submit_inflight: set[str] = set()


async def _submit_retry_sleep(seconds: float) -> None:
    await asyncio.sleep(max(0.0, float(seconds)))


def _cancel_submit_retry(local_id: str) -> None:
    task = _submit_retry_timers.pop(local_id, None)
    if task is not None and not task.done():
        task.cancel()


def _submit_response_safe_retry(resp) -> bool:
    """仅对明确未创建任务的响应重试，避免 502/504 等结果未知时重复建任务。"""
    if resp.status_code == 429:
        return True
    if resp.status_code == 503:
        try:
            payload = resp.json()
        except Exception:
            return False
        return isinstance(payload, dict) and bool(
            payload.get("reason") or payload.get("retryable") is True
        )
    return False


def _schedule_submit_retry(
    local_id: str, delay: float, attempt_no: int | None = None
) -> asyncio.Task:
    """延迟到期后把任务重新放回提交队列；同一任务只保留一个最新定时器。"""
    _cancel_submit_retry(local_id)
    if attempt_no is None:
        meta_now = STATE.get(local_id)
        attempt_no = int(meta_now.get("submit_attempts") or 0) if isinstance(meta_now, dict) else 0
    expected_attempt = int(attempt_no)

    async def runner() -> None:
        try:
            await _submit_retry_sleep(delay)
            meta = STATE.get(local_id)
            if not isinstance(meta, dict) or meta.get("upstream_id"):
                return
            if meta.get("phase") != "submitting":
                return
            if local_id in _submit_inflight:
                return
            if int(meta.get("submit_attempts") or 0) != expected_attempt:
                return
            if meta.get("next_retry_at") is None:
                return
            meta["next_retry_at"] = None
            _save_state()
            _enqueue(local_id)
        except asyncio.CancelledError:
            raise

    task = asyncio.create_task(runner(), name=f"mineru-ui-submit-retry-{local_id}")
    _submit_retry_timers[local_id] = task

    def _cleanup(done_task: asyncio.Task) -> None:
        if _submit_retry_timers.get(local_id) is done_task:
            _submit_retry_timers.pop(local_id, None)

    task.add_done_callback(_cleanup)
    return task

async def _submit_one(local_id: str) -> None:
    meta = STATE.get(local_id)
    if not isinstance(meta, dict) or meta.get("upstream_id"):
        return
    if local_id in _submit_inflight:
        return
    phase = meta.get("phase")
    if phase == "submitting":
        if meta.get("next_retry_at") is not None:
            return
    elif phase != "uploaded":
        return
    _cancel_submit_retry(local_id)
    _submit_inflight.add(local_id)
    try:
        await _submit_one_attempt(local_id)
    finally:
        _submit_inflight.discard(local_id)


async def _submit_one_attempt(local_id: str) -> None:
    meta = STATE.get(local_id)
    if not isinstance(meta, dict) or meta.get("upstream_id"):
        return
    meta["phase"] = "submitting"
    meta["error"] = ""
    meta["next_retry_at"] = None
    attempts = meta.get("submit_attempts")
    if not isinstance(attempts, int) or isinstance(attempts, bool) or attempts < 0:
        attempts = 0
    meta["submit_attempts"] = attempts
    meta.setdefault("last_submit_error", "")
    _save_state()
    source = Path(meta.get("source", ""))
    if not source.is_file():
        meta["phase"] = "error"
        meta["error"] = "source_missing"
        meta["last_submit_error"] = "source_missing"
        meta["next_retry_at"] = None
        _save_state()
        return

    attempt_no = attempts + 1
    meta["submit_attempts"] = attempt_no
    _save_state()
    error_code = ""
    error_detail = ""
    retryable = False
    try:
        async with _client(timeout=TIMEOUT) as client:
            if not CENTER_MODE:
                await _ensure_queue_running(client)
            with open(source, "rb") as fh:
                resp = await client.post(
                    f"{MINERU_API}/api/upload_with_progress",
                    files={"files": (meta.get("filename") or local_id, fh, "application/octet-stream")},
                    data={"source": "api", "tier": meta.get("tier") or "standard"},
                )
        if resp.status_code == 200:
            try:
                raw_payload = resp.json()
            except Exception:
                raw_payload = None
            payload = raw_payload if isinstance(raw_payload, dict) else {}
            task_ids = payload.get("task_ids") or []
            if task_ids:
                meta["upstream_id"] = task_ids[0]
                meta["phase"] = "submitted"
                meta["submitted_at"] = time.time()
                meta["error"] = ""
                meta["last_submit_error"] = ""
                meta["next_retry_at"] = None
                zip_ids = payload.get("zip_ids") or []
                if zip_ids and isinstance(zip_ids[0], str) and zip_ids[0]:
                    meta["zip_object_id"] = zip_ids[0]
                    _ZIP_OBJECT_IDS[task_ids[0]] = zip_ids[0]
                _save_state()
                return
            error_code = "upstream_invalid_response"
            error_detail = resp.text[:300]
            logger.warning(f"提交 71 未返回 task id（结果未知，不自动重试，第 {attempt_no} 次尝试）: {error_detail}")
        elif _submit_response_safe_retry(resp):
            error_code = "upstream_rejected"
            error_detail = f"HTTP {resp.status_code} {resp.text[:300]}"
            retryable = True
            logger.warning(f"提交 71 暂时失败（第 {attempt_no} 次尝试）: {error_detail}")
        elif resp.status_code in (502, 503, 504):
            error_code = "upstream_ambiguous"
            error_detail = f"HTTP {resp.status_code} {resp.text[:300]}"
            logger.warning(f"提交 71 网关异常（结果未知，不自动重试，第 {attempt_no} 次尝试）: {error_detail}")
        else:
            error_code = "upstream_rejected"
            error_detail = f"HTTP {resp.status_code} {resp.text[:300]}"
            logger.warning(f"提交 71 被拒绝（不可重试，第 {attempt_no} 次尝试）: {error_detail}")
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        error_code = "upstream_unreachable"
        error_detail = f"{type(exc).__name__}: {exc}"
        retryable = True
        logger.warning(f"提交 71 连接失败（第 {attempt_no} 次尝试）: {error_detail}")
    except httpx.TimeoutException as exc:
        # 读/写超时时请求可能已到达中心，自动重试可能产生重复任务，保守不重试
        error_code = "upstream_timeout"
        error_detail = f"{type(exc).__name__}: {exc}"
        logger.warning(f"提交 71 超时（不自动重试，第 {attempt_no} 次尝试）: {error_detail}")
    except Exception as exc:
        error_code = "upstream_unreachable"
        error_detail = f"{type(exc).__name__}: {exc}"
        logger.warning(f"提交 71 失败（第 {attempt_no} 次尝试）: {error_detail}")

    if retryable and attempt_no <= SUBMIT_RETRIES:
        retry_index = attempt_no - 1
        delays = SUBMIT_RETRY_DELAYS_S
        delay = delays[min(retry_index, len(delays) - 1)] if delays else 0.0
        meta["last_submit_error"] = error_code
        meta["next_retry_at"] = time.time() + delay
        _save_state()
        logger.warning(
            f"提交 71 将在 {delay:g}s 后进行第 {attempt_no}/{SUBMIT_RETRIES} 次重试: "
            f"{error_code} ({error_detail})"
        )
        _schedule_submit_retry(local_id, delay, attempt_no=attempt_no)
        return

    meta["phase"] = "error"
    meta["error"] = error_code
    meta["last_submit_error"] = error_code
    meta["next_retry_at"] = None
    if retryable and attempt_no > 1:
        logger.warning(f"提交 71 重试 {attempt_no - 1} 次后仍失败: {error_code} ({error_detail})")
    _save_state()
    return


def _load_local_settings() -> dict:
    try:
        raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except Exception:
        raw = {}
    try:
        days = int(raw.get("local_task_days", DEFAULT_LOCAL_SETTINGS["local_task_days"]))
    except (TypeError, ValueError):
        days = DEFAULT_LOCAL_SETTINGS["local_task_days"]
    return {"local_task_days": max(1, min(3650, days))}


def _save_local_settings(data: dict) -> dict:
    current = _load_local_settings()
    merged = {**current, **(data or {})}
    try:
        merged["local_task_days"] = max(1, min(3650, int(merged["local_task_days"])))
    except (TypeError, ValueError):
        merged["local_task_days"] = current["local_task_days"]
    tmp = SETTINGS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(SETTINGS_FILE)
    return merged


async def _prune_local_tasks() -> None:
    """删除超过本机保留期的本地任务记录与源文件（跳过活跃任务）。"""
    days = _load_local_settings()["local_task_days"]
    deadline = time.time() - days * 86400
    async with _client(timeout=httpx.Timeout(10.0)) as client:
        for local_id, meta in list(STATE.items()):
            created = float(meta.get("created_at") or 0)
            # 旧记录可能没有 created_at：时间未知时保守保留，避免刚升级就误删
            if created <= 0 or created > deadline:
                continue
            upstream = meta.get("upstream_id")
            status = meta.get("phase")
            if upstream:
                try:
                    r = await client.get(f"{MINERU_API}/api/task/{upstream}")
                except Exception:
                    continue
                if r.status_code == 404:
                    status = "lost"
                elif r.status_code == 200:
                    status = (r.json().get("status") or "").lower()
                else:
                    continue
            # 只有明确结束（完成/失败/丢失）的才删；未知状态一律视为活跃
            if status not in ("completed", "failed", "lost"):
                continue
            STATE.pop(local_id, None)
            _result_path_cache.pop(local_id, None)
            Path(meta.get("source") or "").unlink(missing_ok=True)
            if upstream:
                _dismiss_upstream(upstream)
    _save_state()


async def _local_retention_loop() -> None:
    await asyncio.sleep(120)
    while True:
        try:
            await _prune_local_tasks()
        except Exception as exc:
            logger.warning(f"本机任务清理失败: {exc}")
        try:
            _prune_external_cache()
        except Exception as exc:
            logger.warning(f"外部任务缓存清理失败: {exc}")
        await asyncio.sleep(LOCAL_RETENTION_INTERVAL_S)


async def _submit_worker() -> None:
    assert _submit_queue is not None
    while True:
        local_id = await _submit_queue.get()
        try:
            await _submit_one(local_id)
        finally:
            _submit_queue.task_done()


def _ensure_worker() -> None:
    """在事件循环内启动后台提交 worker（单并发，避免同时抢租约）。"""
    global _submit_queue, _worker_task
    if _submit_queue is None:
        _submit_queue = asyncio.Queue()
    if _worker_task is None or _worker_task.done():
        _worker_task = asyncio.create_task(_submit_worker())


def _enqueue(local_id: str) -> None:
    _ensure_worker()
    if _submit_queue is not None:
        _submit_queue.put_nowait(local_id)


@app.get("/health")
async def health():
    return {"ok": True}


def _sanitize_engine_settings(payload: dict) -> dict:
    result = {}
    for key in ENGINE_KEYS:
        if key not in (payload or {}):
            continue
        try:
            result[key] = int(payload[key])
        except (TypeError, ValueError):
            continue
    return result


def _same_origin(request: Request) -> None:
    from urllib.parse import urlsplit

    origin = request.headers.get("origin") or request.headers.get("referer")
    host = request.headers.get("host")
    if origin and host and urlsplit(origin).netloc != host:
        raise HTTPException(status_code=403, detail="cross-origin request rejected")


def _engine_headers() -> dict:
    return {"X-Maintenance-Token": MAINTENANCE_TOKEN} if MAINTENANCE_TOKEN else {}


@app.get("/api/settings")
async def get_settings():
    local = _load_local_settings()
    engine = None
    error = None
    if CENTER_MODE:
        return {"local": local, "engine": None, "engine_error": "中心模式下引擎保留设置不可用"}
    if not MAINTENANCE_TOKEN:
        return {"local": local, "engine": None, "engine_error": "未配置维护令牌，引擎设置不可用"}
    try:
        async with _client(timeout=httpx.Timeout(8.0)) as client:
            r = await client.get(f"{MINERU_API}/api/retention", headers=_engine_headers())
        if r.status_code == 200:
            engine = r.json()
        else:
            error = f"HTTP {r.status_code}"
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    return {"local": local, "engine": engine, "engine_error": error}


@app.post("/api/settings")
async def update_settings(request: dict, raw_request: Request):
    _same_origin(raw_request)
    local = _save_local_settings(request.get("local") or {})
    engine = None
    engine_error = None
    payload = _sanitize_engine_settings(request.get("engine") or {})
    if payload:
        if CENTER_MODE:
            engine_error = "中心模式下引擎保留设置不可用"
        elif not MAINTENANCE_TOKEN:
            engine_error = "未配置维护令牌，引擎设置不可用"
        else:
            try:
                async with _client(timeout=httpx.Timeout(10.0)) as client:
                    r = await client.post(f"{MINERU_API}/api/retention", json=payload, headers=_engine_headers())
                if r.status_code == 200:
                    engine = r.json().get("settings")
                else:
                    engine_error = f"HTTP {r.status_code}"
            except Exception as exc:
                engine_error = f"{type(exc).__name__}: {exc}"
    return {"ok": True, "local": local, "engine": engine, "engine_error": engine_error}


@app.get("/api/version")
async def version():
    return {"ui_version": UI_VERSION, "engine": "MinerU"}


@app.post("/api/upload")
async def upload(files: list[UploadFile] = File(...), source: str = Form("api"), tier: str = Form("standard")):
    tier = (tier or "standard").strip().lower()
    if tier not in ALLOWED_TIERS:
        raise HTTPException(status_code=400, detail=f"不支持的解析档位: {tier}")
    created = []
    for f in files:
        suffix = Path(f.filename or "").suffix.lower()
        if suffix not in UPLOAD_EXTS:
            raise HTTPException(status_code=400, detail=f"不支持的文件类型: {suffix or '未知'}")
        local_id = uuid.uuid4().hex
        local_path = UPLOAD_DIR / f"{local_id}{suffix}"
        size = 0
        with open(local_path, "wb") as out:
            while True:
                chunk = await f.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                size += len(chunk)
        meta = {
            "id": local_id,
            "filename": f.filename,
            "size": size,
            "source": str(local_path),
            "created_at": time.time(),
            "upstream_id": None,
            "phase": "uploaded",
            "error": "",
            "tier": tier,
        }
        STATE[local_id] = meta
        _save_state()
        _enqueue(local_id)
        created.append(meta)
    return {"task_ids": [m["id"] for m in created], "tasks": created}


async def _merged_task(meta: dict, client: httpx.AsyncClient) -> dict:
    local_id = meta.get("id")
    item = {
        "task_id": local_id,
        "filename": meta.get("filename"),
        "size": meta.get("size"),
        "origin": "api",
        "created_at": meta.get("created_at"),
        "source_available": Path(meta.get("source", "")).is_file(),
    }
    upstream = meta.get("upstream_id")
    if not upstream:
        status, label, hint = _phase_status(meta)
        item.update({
            "status": status,
            "progress": 0,
            "message": hint,
            "error_message": meta.get("error") or None,
            "queued": False,
            "queue_position": None,
            "label": label,
        })
        return item
    try:
        r = await client.get(f"{MINERU_API}/api/task/{upstream}")
        if r.status_code == 200:
            data = r.json()
            data["task_id"] = local_id
            data["filename"] = meta.get("filename") or data.get("filename")
            data["size"] = meta.get("size")
            data["source_available"] = item["source_available"]
            data["created_at"] = meta.get("created_at")
            return _public_result_path(data)
        cached = EXTERNAL_CACHE.get(upstream)
        if cached and _cached_result_info(upstream):
            data = dict(cached)
            data.update({
                "task_id": local_id, "filename": meta.get("filename") or data.get("filename"),
                "size": meta.get("size"), "external": False, "result_cached": True,
                "source_available": item["source_available"] or bool(_cached_source_info(upstream)),
            })
            return data
        item.update({"status": "lost", "progress": 0, "message": "MinerU 上找不到该任务", "queued": False, "queue_position": None})
        return item
    except Exception:
        cached = EXTERNAL_CACHE.get(upstream)
        if cached and _cached_result_info(upstream):
            data = dict(cached)
            data.update({
                "task_id": local_id, "filename": meta.get("filename") or data.get("filename"),
                "size": meta.get("size"), "external": False, "result_cached": True,
                "source_available": item["source_available"] or bool(_cached_source_info(upstream)),
            })
            return data
        item.update({"status": "unreachable", "progress": 0, "message": "MinerU 不可达", "queued": False, "queue_position": None})
        return item


def _local_phase_item(local_id: str, meta: dict) -> dict:
    item = {
        "task_id": local_id,
        "filename": meta.get("filename"),
        "size": meta.get("size"),
        "origin": "api",
        "created_at": meta.get("created_at"),
        "source_available": Path(meta.get("source", "")).is_file(),
    }
    upstream = meta.get("upstream_id")
    if upstream and upstream in EXTERNAL_CACHE and _cached_result_info(upstream):
        data = dict(EXTERNAL_CACHE[upstream])
        data.update({
            "task_id": local_id,
            "filename": meta.get("filename") or data.get("filename"),
            "size": meta.get("size"),
            "external": False,
            "result_cached": True,
            "source_available": item["source_available"] or bool(_cached_source_info(upstream)),
        })
        return data
    status, label, hint = _phase_status(meta)
    item.update({
        "status": status, "progress": 0, "message": hint,
        "error_message": meta.get("error") or None, "queued": False,
        "queue_position": None, "label": label,
    })
    return item


async def _list_tasks_center() -> dict:
    state_by_upstream = {
        meta.get("upstream_id"): (local_id, meta)
        for local_id, meta in STATE.items()
        if meta.get("upstream_id")
    }
    out: list[dict] = []
    seen_gids: set[str] = set()
    # (out_idx, gid, local_id_or_None, local_meta_or_None)
    pending_fill: list[tuple[int, str, str | None, dict | None]] = []
    async with _client(timeout=httpx.Timeout(10.0)) as client:
        try:
            remote = await _fetch_center_task_list(client)
        except HTTPException:
            raise
        except Exception:
            remote = []
        for item in remote:
            gid = _center_task_gid(item)
            if not gid or not _is_store_id(gid) or gid in DISMISSED or gid in seen_gids:
                continue
            seen_gids.add(gid)
            center_status = str(item.get("status") or "")
            local = state_by_upstream.get(gid)
            cache = EXTERNAL_CACHE.get(gid)
            cache_dict = dict(cache) if isinstance(cache, dict) else None
            cached_info = _cached_result_info(gid) if cache_dict is not None else None
            if local:
                local_id, meta = local
                source_available = (
                    Path(meta.get("source", "")).is_file() or bool(_cached_source_info(gid))
                )
                if cache_dict is not None:
                    # 本地已有推送/缓存元数据：直接拼装列表项，避免逐条查询中心详情
                    task = _public_result_path(dict(cache_dict))
                    task.update({
                        "task_id": local_id,
                        "filename": meta.get("filename") or task.get("filename") or local_id,
                        "size": meta.get("size"),
                        "external": False,
                        "created_at": (
                            meta.get("created_at") or task.get("created_at") or item.get("created_at")
                        ),
                        "source_available": source_available,
                        "result_cached": bool(cached_info),
                    })
                    if center_status:
                        task["status"] = center_status
                    out.append(task)
                    continue
                slot = {
                    "task_id": local_id,
                    "filename": meta.get("filename") or local_id,
                    "size": meta.get("size"),
                    "status": center_status or "pending",
                    "created_at": meta.get("created_at") or item.get("created_at"),
                    "external": False,
                    "source_available": source_available,
                    "result_cached": False,
                }
                out.append(slot)
                pending_fill.append((len(out) - 1, gid, local_id, meta))
            elif cache_dict is not None:
                task = dict(cache_dict)
                task["task_id"] = gid
                task["external"] = True
                if center_status:
                    task["status"] = center_status
                task["source_available"] = _cached_source_info(gid) is not None
                task["result_cached"] = bool(cached_info)
                out.append(task)
            else:
                slot = {
                    "task_id": gid, "filename": gid, "size": None,
                    "status": center_status, "created_at": item.get("created_at"),
                    "external": True, "source_available": False, "result_cached": False,
                }
                out.append(slot)
                pending_fill.append((len(out) - 1, gid, None, None))

        if pending_fill:
            if CENTER_LIST_DETAIL_MAX <= 0:
                pending_fill = []
            elif len(pending_fill) > CENTER_LIST_DETAIL_MAX:
                pending_fill = pending_fill[:CENTER_LIST_DETAIL_MAX]
            sem = asyncio.Semaphore(8)

            async def _fill(idx: int, gid: str, local_id: str | None,
                            meta: dict | None) -> None:
                async with sem:
                    detail = await _center_detail_cached(client, gid)
                if not isinstance(detail, dict):
                    return
                task = _public_result_path(dict(detail))
                if local_id and isinstance(meta, dict):
                    task["task_id"] = local_id
                    task["filename"] = meta.get("filename") or task.get("filename") or local_id
                    task["size"] = meta.get("size")
                    task["external"] = False
                    task["status"] = task.get("status") or out[idx].get("status")
                    task["created_at"] = (
                        meta.get("created_at") or out[idx].get("created_at")
                        or task.get("created_at") or task.get("upload_time")
                    )
                    task["source_available"] = (
                        Path(meta.get("source", "")).is_file() or bool(_cached_source_info(gid))
                    )
                    task["result_cached"] = bool(_cached_result_info(gid))
                else:
                    task["task_id"] = gid
                    task["external"] = True
                    task["source_available"] = False
                    task["result_cached"] = False
                    task["status"] = task.get("status") or out[idx].get("status")
                    task["created_at"] = (
                        out[idx].get("created_at") or task.get("created_at") or task.get("upload_time")
                    )
                out[idx] = task

            await asyncio.gather(*(_fill(idx, gid, lid, meta) for idx, gid, lid, meta in pending_fill))

    # 中心不可达/无对象时的本机保留：缓存任务 + 未缓存的本机任务基础状态
    for gid, cache in list(EXTERNAL_CACHE.items()):
        if gid in seen_gids or gid in DISMISSED or gid in state_by_upstream:
            continue
        cached_now = _cached_result_info(gid)
        if cached_now is None and not (isinstance(cache, dict) and cache.get("ingested")):
            continue
        task = dict(cache)
        task["task_id"] = gid
        task["external"] = True
        task["source_available"] = _cached_source_info(gid) is not None
        task["result_cached"] = cached_now is not None
        out.append(task)
    for local_id, meta in STATE.items():
        upstream = meta.get("upstream_id")
        if upstream and upstream in seen_gids:
            continue
        out.append(_local_phase_item(local_id, meta))
    return {"tasks": out}

@app.get("/api/tasks")
async def list_tasks():
    if CENTER_MODE:
        return await _list_tasks_center()
    out = []
    async with _client(timeout=httpx.Timeout(10.0)) as client:
        for meta in list(STATE.values()):
            out.append(await _merged_task(meta, client))
        # 合并直接调用 71 API 创建、但不在本 UI 记录里的任务（只读）
        try:
            r = await client.get(f"{MINERU_API}/api/tasks")
            remote = r.json() if r.status_code == 200 else []
        except Exception:
            remote = []
        known_upstreams = {m.get("upstream_id") for m in STATE.values() if m.get("upstream_id")}
        seen_external = set()
        for task in remote or []:
            tid = task.get("task_id")
            if not tid or tid in known_upstreams or tid in DISMISSED:
                continue
            if tid in EXTERNAL_CACHE:
                item = dict(EXTERNAL_CACHE[tid])
                item["external"] = True
                item["source_available"] = _cached_source_info(tid) is not None
                item["result_cached"] = True
            else:
                item = _public_result_path(dict(task))
                item["external"] = True
                item["source_available"] = False
            seen_external.add(tid)
            out.append(item)
        # 引擎容器空闲停止后上游任务列表为空：已缓存到 08 的外部任务继续保留展示
        for tid, cached in list(EXTERNAL_CACHE.items()):
            if tid in seen_external or tid in known_upstreams or tid in DISMISSED:
                continue
            item = dict(cached)
            item["external"] = True
            item["source_available"] = _cached_source_info(tid) is not None
            item["result_cached"] = True
            out.append(item)
    return {"tasks": out}


async def _merged_status(local_id: str) -> dict:
    _reject_dismissed(local_id)
    meta = STATE.get(local_id)
    if CENTER_MODE:
        if meta:
            upstream = meta.get("upstream_id")
            if not upstream:
                status, label, hint = _phase_status(meta)
                return {
                    "task_id": local_id, "filename": meta.get("filename"), "size": meta.get("size"),
                    "status": status, "progress": 0, "message": hint,
                    "error_message": meta.get("error") or None, "queued": False,
                    "queue_position": None, "label": label,
                    "created_at": meta.get("created_at"),
                    "source_available": Path(meta.get("source", "")).is_file(),
                }
            cached = EXTERNAL_CACHE.get(upstream)
            if isinstance(cached, dict) and _cached_result_info(upstream):
                data = dict(cached)
                data.update({
                    "task_id": local_id, "filename": meta.get("filename") or data.get("filename"),
                    "size": meta.get("size"), "external": False, "result_cached": True,
                    "source_available": (
                        Path(meta.get("source", "")).is_file() or bool(_cached_source_info(upstream))
                    ),
                })
                return data
            detail = None
            try:
                async with _client(timeout=httpx.Timeout(10.0)) as client:
                    detail = await _fetch_center_detail(client, upstream)
            except HTTPException:
                raise
            except Exception:
                detail = None
            if isinstance(detail, dict):
                data = _public_result_path(dict(detail))
                data["task_id"] = local_id
                data["filename"] = meta.get("filename") or data.get("filename")
                data["size"] = meta.get("size")
                data["source_available"] = (
                    Path(meta.get("source", "")).is_file() or bool(_cached_source_info(upstream))
                )
                data["external"] = False
                if _cached_result_info(upstream):
                    data["result_cached"] = True
                return data
            return _local_phase_item(local_id, meta)
        if not _valid_external_id(local_id):
            raise HTTPException(status_code=400, detail="非法任务 id")
        cached = EXTERNAL_CACHE.get(local_id)
        if isinstance(cached, dict) and (_cached_result_info(local_id) or cached.get("ingested")):
            data = dict(cached)
            data["task_id"] = local_id
            data["external"] = True
            data["result_cached"] = _cached_result_info(local_id) is not None
            data["source_available"] = _cached_source_info(local_id) is not None
            return data
        try:
            async with _client(timeout=httpx.Timeout(15.0)) as client:
                detail = await _fetch_center_detail(client, local_id)
        except HTTPException:
            raise
        if not isinstance(detail, dict):
            raise HTTPException(status_code=404, detail="任务不存在")
        data = _public_result_path(dict(detail))
        data["task_id"] = local_id
        data["external"] = True
        data["source_available"] = False
        return data
    if not meta:
        if not EXTERNAL_ID_RE.match(local_id or ""):
            raise HTTPException(status_code=400, detail="非法任务 id")
        cached = EXTERNAL_CACHE.get(local_id)
        if cached is not None and _cached_result_info(local_id):
            data = dict(cached)
            data["task_id"] = local_id
            data["external"] = True
            data["source_available"] = _cached_source_info(local_id) is not None
            data["result_cached"] = True
            return data
        # 外部 API 任务：直接只读查询 71
        async with _client(timeout=httpx.Timeout(15.0)) as client:
            r = await client.get(f"{MINERU_API}/api/task/{quote(local_id, safe='')}")
        if r.status_code != 200:
            raise HTTPException(status_code=404, detail="任务不存在")
        data = _public_result_path(r.json())
        data["task_id"] = local_id
        data["external"] = True
        data["source_available"] = False
        return data
    async with _client(timeout=httpx.Timeout(15.0)) as client:
        return await _merged_task(meta, client)


@app.get("/api/task/{task_id}")
async def task_status(task_id: str):
    return await _merged_status(task_id)


@app.get("/api/task/{task_id}/source")
async def task_source(task_id: str):
    _reject_dismissed(task_id)
    meta = STATE.get(task_id)
    if meta:
        src = Path(meta.get("source", ""))
        if src.is_file():
            suffix = src.suffix.lower()
            mime = SOURCE_MEDIA.get(suffix, "application/octet-stream")
            return FileResponse(
                str(src),
                media_type=mime,
                headers={
                    "Content-Disposition": f"attachment; filename={quote(src.name)}",
                    "X-Content-Type-Options": "nosniff",
                },
            )
    info = _cached_root_and_meta(task_id)
    if info is None and CENTER_MODE and (task_id in STATE or _valid_external_id(task_id)):
        cache_id = await _ensure_cache_for_task(task_id)
        if cache_id:
            info = _cached_root_and_meta(task_id)
    src = _source_file_in_root(info[0]) if info else None
    if src is None:
        raise HTTPException(status_code=404, detail="没有本地源文件")
    display_name = src.name
    suffix = src.suffix.lower()
    mime = SOURCE_MEDIA.get(suffix, "application/octet-stream")
    return FileResponse(
        str(src),
        media_type=mime,
        headers={
            "Content-Disposition": f"attachment; filename={quote(display_name)}; filename*=UTF-8''{quote(display_name)}",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=604800, immutable",
        },
    )


def _require_upstream(task_id: str) -> str:
    if task_id not in STATE:
        # 外部任务：只接受严格 UUID / 中心 obj_<32hex> 形状，避免任意前缀访问引擎目录
        if not _valid_external_id(task_id):
            raise HTTPException(status_code=400, detail="非法任务 id")
        return task_id
    upstream = _upstream_id(task_id)
    if not upstream:
        raise HTTPException(status_code=409, detail="任务尚未提交到 MinerU")
    return upstream


async def _serve_markdown_from_cache(root: Path, task_id: str, meta: dict, request: Request) -> Response:
    md_files = sorted(root.glob("*.md"))
    if not md_files:
        raise HTTPException(status_code=404, detail="结果 Markdown 不存在")
    text = await asyncio.to_thread(md_files[0].read_text, "utf-8", "replace")
    payload = {
        "task_id": task_id,
        "filename": meta.get("filename") or task_id,
        "md_content": text,
        "txt_content": text,
        "status": "completed",
    }
    content = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    body, extra = await _maybe_gzip(
        content, "application/json", request.headers.get("accept-encoding", "")
    )
    return Response(content=body, media_type="application/json",
                    headers={"Vary": "Accept-Encoding", **extra})


@app.get("/api/task/{task_id}/markdown")
async def task_markdown(task_id: str, request: Request):
    _reject_dismissed(task_id)
    info = _cached_root_and_meta(task_id)
    if info is None and CENTER_MODE and (task_id in STATE or _valid_external_id(task_id)):
        cache_id = await _ensure_cache_for_task(task_id)
        if cache_id:
            info = _cached_root_and_meta(task_id)
    if info is not None:
        root, _rel, meta = info
        return await _serve_markdown_from_cache(root, task_id, meta, request)
    if CENTER_MODE:
        if task_id not in STATE and not _valid_external_id(task_id):
            raise HTTPException(status_code=400, detail="非法任务 id")
        raise HTTPException(status_code=404, detail="结果尚未缓存或任务未完成")
    upstream = _require_upstream(task_id)
    r = await _upstream().get(
        f"{MINERU_API}/api/task/{quote(upstream, safe='')}/markdown",
        timeout=httpx.Timeout(60.0),
    )
    media_type = r.headers.get("content-type", "application/json")
    body, extra = await _maybe_gzip(r.content, media_type, request.headers.get("accept-encoding", ""))
    headers = {"Vary": "Accept-Encoding", **extra}
    return Response(content=body, media_type=media_type, status_code=r.status_code, headers=headers)


@app.get("/api/task/{task_id}/asset")
async def task_asset(task_id: str, request: Request, path: str = Query(...)):
    _reject_dismissed(task_id)
    if not path or path.startswith("/") or ".." in Path(path).parts:
        raise HTTPException(status_code=400, detail="非法路径")
    ext = Path(path).suffix.lower()
    if ext not in ASSET_EXTS:
        raise HTTPException(status_code=400, detail="不支持的文件类型")
    info = _cached_root_and_meta(task_id)
    if info is None and CENTER_MODE and (task_id in STATE or _valid_external_id(task_id)):
        cache_id = await _ensure_cache_for_task(task_id)
        if cache_id:
            info = _cached_root_and_meta(task_id)
    if info is not None:
        root, _rel, _meta = info
        try:
            target = (root / path).resolve()
            target.relative_to(root.resolve())
        except (ValueError, OSError):
            raise HTTPException(status_code=400, detail="非法路径")
        if not target.is_file():
            raise HTTPException(status_code=404, detail="结果文件不存在")
        content = await asyncio.to_thread(target.read_bytes)
        media_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        body, extra = await _maybe_gzip(
            content, media_type, request.headers.get("accept-encoding", "")
        )
        return Response(content=body, media_type=media_type,
                        headers={**_asset_headers(), **extra})
    if CENTER_MODE:
        if task_id not in STATE and not _valid_external_id(task_id):
            raise HTTPException(status_code=400, detail="非法任务 id")
        raise HTTPException(status_code=404, detail="结果尚未缓存或任务未完成")
    _require_upstream(task_id)
    rel = await _result_rel_for(task_id)
    if not rel:
        raise HTTPException(status_code=404, detail="结果目录不存在")
    target = f"{rel}/{path.lstrip('/')}"
    encoded = quote(target, safe="/")
    if QUOTE_TWICE:
        encoded = quote(encoded, safe="/")
    url = f"{MINERU_API}/output/raw/{encoded}"
    r = await _upstream().get(url, timeout=httpx.Timeout(60.0))
    if r.status_code != 200:
        raise HTTPException(status_code=r.status_code, detail="结果文件不存在")
    media_type = r.headers.get("content-type", "application/octet-stream")
    body, extra = await _maybe_gzip(r.content, media_type, request.headers.get("accept-encoding", ""))
    headers = {**_asset_headers(), **extra}
    return Response(content=body, media_type=media_type, headers=headers)


@app.get("/api/task/{task_id}/download")
async def task_download(task_id: str):
    _reject_dismissed(task_id)
    info = _cached_root_and_meta(task_id)
    if info is None and CENTER_MODE and (task_id in STATE or _valid_external_id(task_id)):
        cache_id = await _ensure_cache_for_task(task_id)
        if cache_id:
            info = _cached_root_and_meta(task_id)
    if info is not None:
        cache_id = task_id if task_id not in STATE else str(STATE[task_id].get("upstream_id") or "")
        return await _cached_zip_file_response(cache_id)
    if CENTER_MODE:
        if task_id not in STATE and not _valid_external_id(task_id):
            raise HTTPException(status_code=400, detail="非法任务 id")
        raise HTTPException(status_code=404, detail="结果尚未缓存或任务未完成")
    upstream = _require_upstream(task_id)
    url = f"{MINERU_API}/api/download_zip?task_id={quote(upstream, safe='')}"
    async with _client(timeout=TIMEOUT) as client:
        try:
            r = await client.get(url)
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"下载失败: {exc}")
        if r.status_code != 200:
            raise HTTPException(status_code=r.status_code, detail="下载失败")
        content = await r.aread()
    return Response(
        content=content,
        media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename=mineru-{task_id}.zip"},
    )


@app.get("/api/download")
async def batch_download(task_ids: str = Query(...)):
    """把多个任务的结果 ZIP 直接合并成一个下载包（不拆包）。"""
    ids = list(dict.fromkeys(tid.strip() for tid in task_ids.split(",") if tid.strip()))
    if not ids:
        raise HTTPException(status_code=400, detail="未选择任务")
    if BATCH_MAX_TASKS > 0 and len(ids) > BATCH_MAX_TASKS:
        raise HTTPException(status_code=400, detail=f"一次最多打包 {BATCH_MAX_TASKS} 个任务")
    for tid in ids:
        if tid not in STATE and not _valid_external_id(tid):
            raise HTTPException(status_code=400, detail="非法任务 id")

    used_names: set[str] = set()
    tmp = tempfile.NamedTemporaryFile(prefix="mineru-batch-", suffix=".zip", delete=False)
    tmp_path = tmp.name
    tmp.close()
    try:
        with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_STORED) as out:
            async with _client(timeout=TIMEOUT) as client:
                for local_id in ids:
                    in_state = local_id in STATE
                    meta = STATE.get(local_id) if in_state else (EXTERNAL_CACHE.get(local_id) or {})
                    upstream = meta.get("upstream_id") if in_state else local_id
                    base = os.path.splitext(meta.get("filename") or local_id)[0] or local_id
                    base = "".join(ch for ch in base if ch not in '\\/:*?"<>|').strip() or local_id[:8]
                    unique = base
                    suffix = 2
                    while unique in used_names:
                        unique = f"{base}-{suffix}"
                        suffix += 1
                    used_names.add(unique)
                    cache_id = upstream if in_state else local_id
                    if cache_id and not _cached_result_info(cache_id) and CENTER_MODE:
                        cache_id = await _ensure_cache_for_task(local_id) or ""
                    if cache_id and _cached_result_info(cache_id):
                        nested = tempfile.NamedTemporaryFile(prefix="mineru-one-", suffix=".zip", delete=False)
                        nested_path = nested.name
                        nested.close()
                        try:
                            await asyncio.to_thread(
                                _write_cached_zip_to_file, EXTERNAL_RESULTS_DIR / cache_id, nested_path
                            )
                            out.write(nested_path, f"{unique}.zip")
                        except Exception as exc:
                            out.writestr(f"{unique}-下载失败.txt", str(exc))
                        finally:
                            if os.path.exists(nested_path):
                                os.unlink(nested_path)
                        continue
                    if CENTER_MODE:
                        out.writestr(f"{unique}-下载失败.txt", "结果尚未缓存")
                        continue
                    if not upstream:
                        out.writestr(f"{unique}-未提交.txt", "任务尚未提交到 MinerU")
                        continue
                    try:
                        r = await client.get(f"{MINERU_API}/api/download_zip?task_id={quote(upstream, safe='')}")
                    except httpx.HTTPError as exc:
                        out.writestr(f"{unique}-下载失败.txt", f"{exc}")
                        continue
                    if r.status_code != 200:
                        out.writestr(f"{unique}-下载失败.txt", f"HTTP {r.status_code}")
                        continue
                    out.writestr(f"{unique}.zip", r.content)
        return FileResponse(
            tmp_path,
            media_type="application/zip",
            filename=f"mineru-batch-{int(time.time())}.zip",
            background=BackgroundTask(lambda p=tmp_path: os.path.exists(p) and os.unlink(p)),
        )
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


@app.delete("/api/task/{task_id}")
async def task_delete(task_id: str):
    if task_id in STATE:
        _cancel_submit_retry(task_id)
        meta = STATE.pop(task_id, None)
        _result_path_cache.pop(task_id, None)
        if meta and meta.get("source"):
            Path(meta["source"]).unlink(missing_ok=True)
        _save_state()
        # 本地记录删掉后，引擎侧同一任务不能再以“外部任务”身份重新出现
        if meta and meta.get("upstream_id"):
            _dismiss_upstream(meta["upstream_id"])
            _remove_external_cache(meta["upstream_id"])
            _result_path_cache.pop(meta["upstream_id"], None)
        return {"ok": True}
    if _valid_external_id(task_id):
        # 外部任务：隐藏并清理 08 本地缓存副本，不删除引擎/中心侧记录
        _dismiss_upstream(task_id)
        _remove_external_cache(task_id)
        _result_path_cache.pop(task_id, None)
        return {"ok": True}
    raise HTTPException(status_code=403, detail="外部 API 任务请在 71/MinerU 侧管理")


@app.post("/api/task/{task_id}/retry")
async def task_retry(task_id: str):
    meta = STATE.get(task_id)
    if not meta:
        raise HTTPException(status_code=403, detail="外部 API 任务不支持重试")
    if meta.get("upstream_id"):
        raise HTTPException(status_code=400, detail="任务已提交，无需重试")
    _cancel_submit_retry(task_id)
    meta["phase"] = "uploaded"
    meta["error"] = ""
    meta["submit_attempts"] = 0
    meta["last_submit_error"] = ""
    meta["next_retry_at"] = None
    _save_state()
    _enqueue(task_id)
    return {"ok": True}


def _safe_ingest_rel(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    rel = _rel_output_path(value).replace("\\", "/").strip("/")
    if not rel or rel.startswith("/"):
        return None
    parts = rel.split("/")
    if any(p in ("", ".", "..") or "\\" in p for p in parts):
        return None
    return rel


def _safe_source_name(name: object) -> str | None:
    raw = str(name or "").replace("\\", "/").split("/")[-1].strip()
    if not raw or raw in (".", ".."):
        return None
    raw = "".join(ch for ch in raw if ch not in "\x00\r\n:\"\\")  # 禁止控制符/路径分隔符
    if not raw:
        return None
    if Path(raw).suffix.lower() not in UPLOAD_EXTS:
        return None
    return raw[:200]


async def _save_upload_to_temp(upload: UploadFile, directory: Path, prefix: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    tmp_path = directory / f"{prefix}{uuid.uuid4().hex}"
    total = 0
    last_check = 0
    try:
        with open(tmp_path, "wb") as out:
            while True:
                chunk = await upload.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if INGEST_MAX_BYTES > 0 and total > INGEST_MAX_BYTES:
                    raise HTTPException(status_code=413, detail="ingest file too large")
                if total - last_check >= 16 * 1024 * 1024:
                    last_check = total
                    free = _disk_free_bytes(directory)
                    if free < 0 or free <= INGEST_MIN_FREE_BYTES + len(chunk):
                        raise HTTPException(status_code=507, detail="磁盘空间不足")
                out.write(chunk)
        free = _disk_free_bytes(directory)
        if free < 0 or free <= INGEST_MIN_FREE_BYTES:
            raise HTTPException(status_code=507, detail="磁盘空间不足")
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return tmp_path


@app.post("/internal/ingest/task")
async def ingest_task(
    request: Request,
    meta: str = Form(...),
    result: UploadFile | None = File(None),
    source: UploadFile | None = File(None),
):
    """70/71 控制器推送任务元数据 + 结果 ZIP + 源文件到 08，08 确认后控制器才允许停容器。"""
    if not INGEST_TOKEN:
        raise HTTPException(status_code=503, detail="ingest 未配置")
    got = request.headers.get("x-ingest-token") or ""
    if not got or not secrets.compare_digest(got, INGEST_TOKEN):
        raise HTTPException(status_code=401, detail="unauthorized")
    try:
        meta_obj = json.loads(meta)
    except Exception:
        raise HTTPException(status_code=400, detail="invalid meta")
    if not isinstance(meta_obj, dict):
        raise HTTPException(status_code=400, detail="invalid meta")
    key = meta_obj.get("task_id") or meta_obj.get("local_id")
    if not _is_store_id(key):
        raise HTTPException(status_code=400, detail="invalid task_id")
    if key in DISMISSED:
        return {"ok": True, "task_id": key, "skipped": "dismissed"}
    status = str(meta_obj.get("status") or "completed").lower()
    rel = None
    if result is not None:
        rel = _safe_ingest_rel(meta_obj.get("result_rel") or meta_obj.get("result_path"))
        if not rel:
            raise HTTPException(status_code=400, detail="invalid result path")
    result_tmp = None
    source_tmp = None
    tmp_dir = None
    source_available = False
    try:
        if result is not None:
            result_tmp = await _save_upload_to_temp(result, EXTERNAL_RESULTS_DIR, f".ingestzip-{key}-")
        source_name = None
        if source is not None:
            source_name = _safe_source_name(source.filename or "source.pdf")
            if source_name:
                source_tmp = await _save_upload_to_temp(source, EXTERNAL_RESULTS_DIR, f".ingestsrc-{key}-")
        cache_meta = {
            k: v for k, v in meta_obj.items()
            if k not in ("task_id", "result_rel", "source_name")
        }
        cache_meta.update({
            "task_id": key,
            "external": True,
            "ingested": True,
            "result_cached": False,
            "source_available": False,
            "cached_at": time.time(),
        })
        if result_tmp is not None:
            tmp_dir = EXTERNAL_RESULTS_DIR / f".ingest-{key}-{uuid.uuid4().hex}"
            tmp_dir.mkdir(parents=True, exist_ok=False)
            if not _extract_zip_safely(result_tmp, tmp_dir, allowed_prefix=rel):
                raise HTTPException(status_code=400, detail="invalid result zip")
            target_root = tmp_dir / rel
            if not target_root.is_dir():
                raise HTTPException(status_code=400, detail="result path mismatch")
            if source_tmp is not None and source_name:
                src_dir = target_root / "source"
                src_dir.mkdir(parents=True, exist_ok=True)
                await asyncio.to_thread(shutil.copyfile, source_tmp, src_dir / source_name)
            source_available = _source_file_in_root(target_root) is not None
            cache_meta.update({
                "status": "completed",
                "result_cached": True,
                "source_available": source_available,
                "cached_rel": rel,
                "result_path": f"./output/{rel}",
            })
            dest = EXTERNAL_RESULTS_DIR / key
            with _external_lock:
                if key in DISMISSED:
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                    return {"ok": True, "task_id": key, "skipped": "dismissed"}
                if dest.exists():
                    shutil.rmtree(dest, ignore_errors=True)
                tmp_dir.rename(dest)
                EXTERNAL_CACHE[key] = cache_meta
                _ZIP_OBJECT_IDS.pop(key, None)
                _prune_external_cache()
            tmp_dir = None
        else:
            cache_meta.update({
                "status": status or "failed",
                "result_cached": False,
                "source_available": False,
            })
            with _external_lock:
                if key in DISMISSED:
                    return {"ok": True, "task_id": key, "skipped": "dismissed"}
                EXTERNAL_CACHE[key] = cache_meta
                _prune_external_cache()
        await asyncio.to_thread(_save_external_cache)
        _CENTER_DETAIL_CACHE.pop(key, None)
        _CENTER_NEGATIVE_CACHE.pop(key, None)
        return {
            "ok": True,
            "task_id": key,
            "result_cached": bool(cache_meta.get("result_cached")),
            "source_available": source_available,
        }
    finally:
        for item in (result_tmp, source_tmp):
            if item is not None and item.exists():
                item.unlink(missing_ok=True)
        if tmp_dir is not None and tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)


async def _yz_login_callback(ticket: str):
    if not ticket:
        return RedirectResponse(url=_yz_login_redirect_url(), status_code=302)
    user = await _verify_yz_ticket(ticket)
    if not user:
        logger.warning("yz-login 回调验票失败，重定向回登录页")
        return RedirectResponse(url=_yz_login_redirect_url(), status_code=302)
    resp = RedirectResponse(url="/", status_code=302)
    resp.set_cookie(
        SESSION_COOKIE, _make_session_cookie(user),
        max_age=SESSION_TTL_S, httponly=True, samesite="lax", path="/",
    )
    logger.info(f"用户登录成功: {user.get('display_name')}({user.get('username')})")
    return resp


@app.get("/")
async def index(request: Request, ticket: str = ""):
    # yz-login 注册的 app_url 为根路径，登录后带 ?ticket=xxx 跳回
    if ticket:
        return await _yz_login_callback(ticket)
    if _verify_session_cookie(request.cookies.get(SESSION_COOKIE, "")) is None:
        return RedirectResponse(url=_yz_login_redirect_url(), status_code=302)
    return FileResponse(str(BASE_DIR / "static" / "index.html"))


@app.get("/callback")
async def yz_login_callback(ticket: str = ""):
    return await _yz_login_callback(ticket)


@app.get("/logout")
async def logout():
    """清本地会话 Cookie 后跳 yz-login 登出，再回到根路径触发登录页。"""
    resp = RedirectResponse(url=_yz_logout_redirect_url(), status_code=302)
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


@app.get("/api/auth/me")
async def auth_me(request: Request):
    user = _verify_session_cookie(request.cookies.get(SESSION_COOKIE, ""))
    if user is None:
        return JSONResponse(status_code=401, content={"ok": False})
    return {
        "ok": True,
        "username": user.get("u"),
        "display_name": user.get("d"),
        "is_admin": user.get("admin", 0),
    }


app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
