"""MinerU 独立 WebUI（08:5560）。

只做 UI 与代理：任务、解析、租约/加载仍由 71 的 MinerU/Aster 完成；
本服务不加载模型、不接触控制口令牌。
"""
from __future__ import annotations

import io
import json
import mimetypes
import os
import shutil
import tempfile
import time
import uuid
import zipfile
from pathlib import Path
from urllib.parse import quote

import asyncio

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, Response
from starlette.background import BackgroundTask
from fastapi.staticfiles import StaticFiles

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("MINERU_UI_DATA", str(BASE_DIR / "data"))).resolve()
UPLOAD_DIR = DATA_DIR / "uploads"
STATE_FILE = DATA_DIR / "tasks.json"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

MINERU_API = os.getenv("MINERU_API_URL", "http://192.168.0.71:5555").rstrip("/")
UI_VERSION = os.getenv("MINERU_UI_VERSION", "1.0.14")
BATCH_MAX_TASKS = int(os.getenv("MINERU_UI_BATCH_MAX_TASKS", "50"))
BATCH_MAX_BYTES = int(os.getenv("MINERU_UI_BATCH_MAX_BYTES", str(4 * 1024**3)))
TIMEOUT = httpx.Timeout(connect=5.0, read=320.0, write=900.0, pool=10.0)
ASSET_EXTS = {".json", ".md", ".txt", ".jpg", ".jpeg", ".png", ".bmp", ".webp", ".gif", ".tif", ".tiff"}

app = FastAPI(title="MinerU UI", version="1.0.0")


def _load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(STATE_FILE)


async def _ensure_queue(client: httpx.AsyncClient) -> None:
    try:
        r = await client.get(f"{MINERU_API}/api/queue/status")
        if r.status_code == 200 and r.json().get("queue_status") != "running":
            await client.post(f"{MINERU_API}/api/queue/start")
    except Exception:
        pass


def _task_meta(task_id: str) -> dict:
    state = _load_state()
    return state.get(task_id, {})


def _rel_output_path(result_path: str) -> str:
    p = str(result_path or "")
    for prefix in ("./output/", "/app/output/", "output/"):
        if p.startswith(prefix):
            return p[len(prefix):].strip("/")
    return p.strip("/")


@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/api/version")
async def version():
    # 不向前端暴露内网引擎地址与精确版本（避免信息泄露）
    return {"ui_version": UI_VERSION, "engine": "MinerU"}


@app.post("/api/upload")
async def upload(files: list[UploadFile] = File(...), source: str = Form("api")):
    state = _load_state()
    created = []
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        await _ensure_queue(client)
        for f in files:
            raw = await f.read()
            suffix = Path(f.filename or "").suffix.lower()
            local_id = uuid.uuid4().hex
            local_path = UPLOAD_DIR / f"{local_id}{suffix}"
            local_path.write_bytes(raw)
            try:
                resp = await client.post(
                    f"{MINERU_API}/api/upload_with_progress",
                    files={"files": (f.filename or local_id, raw, f.content_type or "application/octet-stream")},
                    data={"source": source},
                )
            except httpx.HTTPError as exc:
                local_path.unlink(missing_ok=True)
                raise HTTPException(status_code=502, detail=f"MinerU 不可达: {exc}")
            if resp.status_code != 200:
                local_path.unlink(missing_ok=True)
                raise HTTPException(status_code=resp.status_code, detail=resp.text[:500])
            data = resp.json()
            for task_id in data.get("task_ids", []):
                state[task_id] = {
                    "id": task_id,
                    "filename": f.filename,
                    "size": len(raw),
                    "source": str(local_path),
                    "created_at": time.time(),
                }
                created.append(task_id)
    _save_state(state)
    return {"task_ids": created, "tasks": [state[t] for t in created]}


@app.get("/api/tasks")
async def list_tasks():
    state = _load_state()
    out = []
    async with httpx.AsyncClient(timeout=httpx.Timeout(10.0)) as client:
        for task_id, meta in state.items():
            item = {"task_id": task_id, "filename": meta.get("filename"), "size": meta.get("size")}
            try:
                r = await client.get(f"{MINERU_API}/api/task/{task_id}")
                if r.status_code == 200:
                    item.update(r.json())
                else:
                    item.update({"status": "lost", "progress": 0})
            except Exception:
                item.update({"status": "unreachable", "progress": 0})
            item["source_available"] = Path(meta.get("source", "")).is_file()
            out.append(item)
    return {"tasks": out}


async def _status(task_id: str) -> dict:
    async with httpx.AsyncClient(timeout=httpx.Timeout(15.0)) as client:
        r = await client.get(f"{MINERU_API}/api/task/{task_id}")
    if r.status_code == 404:
        raise HTTPException(status_code=404, detail="任务不存在")
    if r.status_code != 200:
        raise HTTPException(status_code=502, detail="MinerU 状态查询失败")
    return r.json()


@app.get("/api/task/{task_id}")
async def task_status(task_id: str):
    return await _status(task_id)


@app.get("/api/task/{task_id}/source")
async def task_source(task_id: str):
    meta = _task_meta(task_id)
    src = Path(meta.get("source", ""))
    if not src.is_file():
        raise HTTPException(status_code=404, detail="源文件不存在")
    mime = mimetypes.guess_type(str(src))[0] or "application/octet-stream"
    return FileResponse(str(src), media_type=mime)


@app.get("/api/task/{task_id}/markdown")
async def task_markdown(task_id: str):
    async with httpx.AsyncClient(timeout=httpx.Timeout(60.0)) as client:
        r = await client.get(f"{MINERU_API}/api/task/{task_id}/markdown")
    return Response(content=r.content, media_type=r.headers.get("content-type", "application/json"), status_code=r.status_code)


@app.get("/api/task/{task_id}/asset")
async def task_asset(task_id: str, path: str = Query(...)):
    if not path or path.startswith("/") or ".." in Path(path).parts:
        raise HTTPException(status_code=400, detail="非法路径")
    ext = Path(path).suffix.lower()
    if ext not in ASSET_EXTS:
        raise HTTPException(status_code=400, detail="不支持的文件类型")
    data = await _status(task_id)
    rel = _rel_output_path(data.get("result_path") or "")
    if not rel:
        raise HTTPException(status_code=404, detail="结果目录不存在")
    target = f"{rel}/{path.lstrip('/')}"
    url = f"{MINERU_API}/output/raw/{quote(target, safe='/')}"
    async with httpx.AsyncClient(timeout=httpx.Timeout(60.0)) as client:
        r = await client.get(url)
    if r.status_code != 200:
        raise HTTPException(status_code=r.status_code, detail="结果文件不存在")
    return Response(content=r.content, media_type=r.headers.get("content-type", "application/octet-stream"))


def _safe_zip_member(name: str) -> str | None:
    """过滤 zip 成员路径，拒绝绝对路径与 .. 穿越。"""
    clean = str(name or "").replace("\\", "/").lstrip("/")
    parts = [p for p in clean.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    return "/".join(parts)


@app.get("/api/download")
async def batch_download(task_ids: str = Query(...)):
    """把多个已完成任务的结果 ZIP 合并成一个下载包（临时文件 + 流式复制）。"""
    ids = list(dict.fromkeys(tid.strip() for tid in task_ids.split(",") if tid.strip()))
    if not ids:
        raise HTTPException(status_code=400, detail="未选择任务")
    if len(ids) > BATCH_MAX_TASKS:
        raise HTTPException(status_code=400, detail=f"一次最多打包 {BATCH_MAX_TASKS} 个任务")

    state = _load_state()
    used_names: set[str] = set()
    total_bytes = 0
    tmp = tempfile.NamedTemporaryFile(prefix="mineru-batch-", suffix=".zip", delete=False)
    tmp_path = tmp.name
    tmp.close()

    def _copy_member(inner: zipfile.ZipFile, info: zipfile.ZipInfo, dst: zipfile.ZipFile, arcname: str) -> int:
        with inner.open(info) as src, dst.open(arcname, "w") as out:
            shutil.copyfileobj(src, out, 64 * 1024)
        return int(info.file_size)

    try:
        with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as out:
            async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                for tid in ids:
                    meta = state.get(tid, {})
                    base = os.path.splitext(meta.get("filename") or tid)[0] or tid
                    base = "".join(ch for ch in base if ch not in '\\/:*?"<>|').strip() or tid[:8]
                    unique = base
                    suffix = 2
                    while unique in used_names:
                        unique = f"{base}-{suffix}"
                        suffix += 1
                    used_names.add(unique)
                    try:
                        r = await client.get(f"{MINERU_API}/api/download_zip?task_id={quote(tid)}")
                    except httpx.HTTPError as exc:
                        out.writestr(f"{unique}/下载失败.txt", f"{exc}")
                        continue
                    if r.status_code != 200:
                        out.writestr(f"{unique}/下载失败.txt", f"HTTP {r.status_code}")
                        continue
                    try:
                        with zipfile.ZipFile(io.BytesIO(r.content)) as inner:
                            for info in inner.infolist():
                                if info.is_dir():
                                    continue
                                member = _safe_zip_member(info.filename)
                                if member is None:
                                    continue
                                total_bytes += int(info.file_size)
                                if total_bytes > BATCH_MAX_BYTES:
                                    raise HTTPException(status_code=413, detail="批量包超过大小上限")
                                await asyncio.to_thread(_copy_member, inner, info, out, f"{unique}/{member}")
                    except zipfile.BadZipFile:
                        out.writestr(f"{unique}/{unique}.zip", r.content)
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


@app.get("/api/task/{task_id}/download")
async def task_download(task_id: str):
    url = f"{MINERU_API}/api/download_zip?task_id={quote(task_id)}"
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


@app.delete("/api/task/{task_id}")
async def task_delete(task_id: str):
    state = _load_state()
    meta = state.pop(task_id, None)
    _save_state(state)
    if meta and meta.get("source"):
        Path(meta["source"]).unlink(missing_ok=True)
    return {"ok": True}


@app.get("/")
async def index():
    return FileResponse(str(BASE_DIR / "static" / "index.html"))


app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
