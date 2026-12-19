"""MinerU 独立 WebUI（08:5560）。

前端只与本服务交互；文件先落在 08，提交 71、等待租约/加载、解析全部在
服务端后台进行，关闭浏览器不影响任务。
"""
from __future__ import annotations

import asyncio
import gzip
import io
import json
import shutil
import stat
from contextlib import asynccontextmanager
import mimetypes
import os
import re
import tempfile
import threading
import time
import uuid
import zipfile
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, Response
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
UI_VERSION = os.getenv("MINERU_UI_VERSION", "1.0.54")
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
    "upstream_invalid_response": "MinerU 返回异常（未返回任务 id）",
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
        _upstream_client = httpx.AsyncClient(
            timeout=TIMEOUT,
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=32),
        )
    return _upstream_client


async def _close_upstream() -> None:
    global _upstream_client
    if _upstream_client is not None:
        await _upstream_client.aclose()
        _upstream_client = None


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
    await _close_upstream()


app = FastAPI(title="MinerU UI", version=UI_VERSION, lifespan=_lifespan)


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
    return {item for item in raw if isinstance(item, str) and EXTERNAL_ID_RE.match(item)}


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
    if not task_id or not EXTERNAL_ID_RE.match(task_id):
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
        if isinstance(tid, str) and EXTERNAL_ID_RE.match(tid) and isinstance(meta, dict):
            out[tid] = meta
    return out


EXTERNAL_CACHE: dict = _load_external_cache()
_external_lock = threading.Lock()


def _save_external_cache() -> None:
    with _external_lock:
        tmp = EXTERNAL_CACHE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(EXTERNAL_CACHE, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(EXTERNAL_CACHE_FILE)


def _remove_external_cache(task_id: str) -> None:
    """删除本 UI 本地缓存的外部任务结果（不触碰引擎侧数据）。"""
    with _external_lock:
        EXTERNAL_CACHE.pop(task_id, None)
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


def _extract_zip_safely(zip_source, dest: Path) -> bool:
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


async def _download_external_zip_to_file(task_id: str, dest: Path) -> bool:
    """流式下载结果 ZIP 到本地临时文件（默认不限制大小，保留磁盘余量并避免占用内存）。"""
    url = f"{MINERU_API}/api/download_zip?task_id={quote(task_id, safe='')}"
    limit = EXTERNAL_ZIP_MAX_BYTES
    total = 0
    last_disk_check = 0
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=10.0)) as client:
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
        cached_at = float(meta.get("cached_at") or 0)
        if cached_at <= 0 or cached_at < cutoff:
            EXTERNAL_CACHE.pop(tid, None)
            shutil.rmtree(EXTERNAL_RESULTS_DIR / tid, ignore_errors=True)
            removed += 1
    if len(EXTERNAL_CACHE) > EXTERNAL_CACHE_MAX:
        items = sorted(EXTERNAL_CACHE.items(), key=lambda kv: float(kv[1].get("cached_at") or 0))
        for tid, _meta in items[: len(items) - EXTERNAL_CACHE_MAX]:
            EXTERNAL_CACHE.pop(tid, None)
            shutil.rmtree(EXTERNAL_RESULTS_DIR / tid, ignore_errors=True)
            removed += 1
    if removed:
        try:
            _save_external_cache()
        except Exception:
            pass
    return removed


async def _cache_external_task(task: dict) -> bool:
    """把外部 API 任务的结果 ZIP 缓存到 08 本地，供后续查看/下载与持久列表。"""
    tid = task.get("task_id")
    if not isinstance(tid, str) or not EXTERNAL_ID_RE.match(tid):
        return False
    if tid in DISMISSED or tid in STATE:
        return False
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
        if not _extract_zip_safely(tmp_zip, tmp):
            return False
        if not (tmp / rel).is_dir():
            # 上游 ZIP 结构可能与 result_path 不一致时不缓存，避免产生坏预览
            return False
        if dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        tmp.rename(dest)
    finally:
        if tmp_zip.exists():
            tmp_zip.unlink(missing_ok=True)
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
    source_available = _source_file_in_root(dest / rel) is not None
    meta = dict(task)
    meta.update({
        "task_id": tid,
        "external": True,
        "source_available": source_available,
        "status": "completed",
        "result_cached": True,
        "cached_rel": rel,
        "result_path": f"./output/{rel}",
        "cached_at": time.time(),
    })
    EXTERNAL_CACHE[tid] = meta
    _prune_external_cache()
    _save_external_cache()
    return True


_EXTERNAL_CACHE_FAILURES: dict[str, dict] = {}


async def _external_cache_loop() -> None:
    await asyncio.sleep(min(2.0, max(0.5, EXTERNAL_CACHE_INTERVAL_S)))
    while True:
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(10.0)) as client:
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


async def _submit_one(local_id: str) -> None:
    meta = STATE.get(local_id)
    if not meta or meta.get("upstream_id"):
        return
    meta["phase"] = "submitting"
    meta["error"] = ""
    _save_state()
    source = Path(meta.get("source", ""))
    if not source.is_file():
        meta["phase"] = "error"
        meta["error"] = "source_missing"
        _save_state()
        return
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            await _ensure_queue_running(client)
            with open(source, "rb") as fh:
                resp = await client.post(
                    f"{MINERU_API}/api/upload_with_progress",
                    files={"files": (meta.get("filename") or local_id, fh, "application/octet-stream")},
                    data={"source": "api", "tier": meta.get("tier") or "standard"},
                )
        if resp.status_code == 200:
            task_ids = resp.json().get("task_ids") or []
            if task_ids:
                meta["upstream_id"] = task_ids[0]
                meta["phase"] = "submitted"
                meta["submitted_at"] = time.time()
            else:
                meta["phase"] = "error"
                meta["error"] = "upstream_invalid_response"
                logger.warning(f"提交 71 未返回 task id: {resp.text[:300]}")
        else:
            meta["phase"] = "error"
            meta["error"] = "upstream_rejected"
            logger.warning(f"提交 71 被拒绝: HTTP {resp.status_code} {resp.text[:300]}")
    except Exception as exc:
        meta["phase"] = "error"
        meta["error"] = "upstream_unreachable"
        logger.warning(f"提交 71 失败: {type(exc).__name__}: {exc}")
    _save_state()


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
    async with httpx.AsyncClient(timeout=httpx.Timeout(10.0)) as client:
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
    if not MAINTENANCE_TOKEN:
        return {"local": local, "engine": None, "engine_error": "未配置维护令牌，引擎设置不可用"}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(8.0)) as client:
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
        if not MAINTENANCE_TOKEN:
            engine_error = "未配置维护令牌，引擎设置不可用"
        else:
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(10.0)) as client:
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
        item.update({"status": "lost", "progress": 0, "message": "MinerU 上找不到该任务", "queued": False, "queue_position": None})
        return item
    except Exception:
        item.update({"status": "unreachable", "progress": 0, "message": "MinerU 不可达", "queued": False, "queue_position": None})
        return item


@app.get("/api/tasks")
async def list_tasks():
    out = []
    async with httpx.AsyncClient(timeout=httpx.Timeout(10.0)) as client:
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
    meta = STATE.get(local_id)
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
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0)) as client:
            r = await client.get(f"{MINERU_API}/api/task/{quote(local_id, safe='')}")
        if r.status_code != 200:
            raise HTTPException(status_code=404, detail="任务不存在")
        data = _public_result_path(r.json())
        data["task_id"] = local_id
        data["external"] = True
        data["source_available"] = False
        return data
    async with httpx.AsyncClient(timeout=httpx.Timeout(15.0)) as client:
        return await _merged_task(meta, client)


@app.get("/api/task/{task_id}")
async def task_status(task_id: str):
    return await _merged_status(task_id)


@app.get("/api/task/{task_id}/source")
async def task_source(task_id: str):
    meta = STATE.get(task_id)
    if not meta:
        src = None
        if EXTERNAL_ID_RE.match(task_id or ""):
            src = _cached_source_info(task_id)
        if src is None:
            raise HTTPException(status_code=404, detail="外部 API 任务没有本地源文件")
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
    src = Path(meta.get("source", ""))
    if not src.is_file():
        raise HTTPException(status_code=404, detail="源文件不存在")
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


def _require_upstream(task_id: str) -> str:
    if task_id not in STATE:
        # 外部 API 任务：只接受严格 UUID 形状，避免用任意前缀访问引擎任务/目录
        if not EXTERNAL_ID_RE.match(task_id or ""):
            raise HTTPException(status_code=400, detail="非法任务 id")
        return task_id
    upstream = _upstream_id(task_id)
    if not upstream:
        raise HTTPException(status_code=409, detail="任务尚未提交到 MinerU")
    return upstream


@app.get("/api/task/{task_id}/markdown")
async def task_markdown(task_id: str, request: Request):
    if task_id not in STATE:
        cached = _cached_result_info(task_id)
        if cached:
            root, _rel = cached
            md_files = sorted(root.glob("*.md"))
            if not md_files:
                raise HTTPException(status_code=404, detail="结果 Markdown 不存在")
            text = await asyncio.to_thread(md_files[0].read_text, "utf-8", "replace")
            meta = EXTERNAL_CACHE.get(task_id) or {}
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
    if not path or path.startswith("/") or ".." in Path(path).parts:
        raise HTTPException(status_code=400, detail="非法路径")
    ext = Path(path).suffix.lower()
    if ext not in ASSET_EXTS:
        raise HTTPException(status_code=400, detail="不支持的文件类型")
    if task_id not in STATE:
        cached = _cached_result_info(task_id)
        if cached:
            root, _rel = cached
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
    if task_id not in STATE and _cached_result_info(task_id):
        content = await asyncio.to_thread(_zip_cached_result, task_id)
        return Response(
            content=content,
            media_type="application/zip",
            headers={"Content-Disposition": f"attachment; filename=mineru-{task_id}.zip"},
        )
    upstream = _require_upstream(task_id)
    url = f"{MINERU_API}/api/download_zip?task_id={quote(upstream, safe='')}"
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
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
        if tid not in STATE and not EXTERNAL_ID_RE.match(tid):
            raise HTTPException(status_code=400, detail="非法任务 id")

    used_names: set[str] = set()
    tmp = tempfile.NamedTemporaryFile(prefix="mineru-batch-", suffix=".zip", delete=False)
    tmp_path = tmp.name
    tmp.close()
    try:
        with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_STORED) as out:
            async with httpx.AsyncClient(timeout=TIMEOUT) as client:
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
                    if not upstream:
                        out.writestr(f"{unique}-未提交.txt", "任务尚未提交到 MinerU")
                        continue
                    if not in_state and _cached_result_info(local_id):
                        try:
                            out.writestr(f"{unique}.zip", await asyncio.to_thread(_zip_cached_result, local_id))
                        except Exception as exc:
                            out.writestr(f"{unique}-下载失败.txt", str(exc))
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
        meta = STATE.pop(task_id, None)
        _result_path_cache.pop(task_id, None)
        if meta and meta.get("source"):
            Path(meta["source"]).unlink(missing_ok=True)
        _save_state()
        # 本地记录删掉后，引擎侧同一任务不能再以“外部任务”身份重新出现
        if meta and meta.get("upstream_id"):
            _dismiss_upstream(meta["upstream_id"])
        return {"ok": True}
    if EXTERNAL_ID_RE.match(task_id or ""):
        # 外部 API 任务：隐藏并清理 08 本地缓存副本，不删除引擎侧记录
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
    meta["phase"] = "uploaded"
    meta["error"] = ""
    _save_state()
    _enqueue(task_id)
    return {"ok": True}


@app.get("/")
async def index():
    return FileResponse(str(BASE_DIR / "static" / "index.html"))


app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
