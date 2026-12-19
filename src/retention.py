"""71 侧文件/任务生命周期清理。

- 结果目录：超过保留天数或总量超上限时，按最旧优先删除（跳过活跃任务）
- 失败上传的源文件：超过保留天数清理
- 任务记录/文件列表：已结束且超过保留天数的任务从内存与 file_list 移除
"""
from __future__ import annotations

import json
import os
import shutil
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from loguru import logger

DEFAULT_SETTINGS: dict[str, Any] = {
    "output_days": 30,       # 结果目录保留天数
    "output_max_gb": 100,    # 结果总量上限（GB），按最旧优先删
    "failed_days": 7,        # 失败上传源文件保留天数
    "task_days": 30,         # 已完成/失败任务记录与文件列表保留天数
}

_RANGES = {
    "output_days": (1, 3650),
    "output_max_gb": (1, 100000),
    "failed_days": (1, 365),
    "task_days": (1, 3650),
}

_SETTINGS_LOCK = threading.Lock()


def settings_file(base_dir: str | Path) -> Path:
    return Path(base_dir) / "retention.json"


def load_settings(base_dir: str | Path) -> dict[str, Any]:
    path = settings_file(base_dir)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        raw = {}
    return validate_settings(raw)


def validate_settings(raw: dict[str, Any] | None) -> dict[str, Any]:
    data = dict(DEFAULT_SETTINGS)
    for key, value in (raw or {}).items():
        if key not in DEFAULT_SETTINGS:
            continue
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        low, high = _RANGES[key]
        data[key] = max(low, min(high, number))
    return data


def save_settings(base_dir: str | Path, raw: dict[str, Any]) -> dict[str, Any]:
    settings = validate_settings({**load_settings(base_dir), **(raw or {})})
    path = settings_file(base_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _SETTINGS_LOCK:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(settings, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)
    return settings


def _dir_size(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def output_stats(output_dir: str | Path) -> dict[str, Any]:
    root = Path(output_dir)
    dirs = files = total = 0
    if root.is_dir():
        for entry in root.iterdir():
            try:
                if entry.is_dir():
                    dirs += 1
                    total += _dir_size(entry)
                elif entry.is_file():
                    files += 1
                    total += entry.stat().st_size
            except OSError:
                pass
    return {"dirs": dirs, "files": files, "bytes": total}


def _active_prefixes(task_manager, output_dir: str | Path | None = None) -> set[str]:
    """活跃任务（未结束）的目录前缀，清理时跳过。"""
    prefixes = set()
    root = Path(output_dir).resolve() if output_dir is not None else None
    try:
        for task in task_manager.tasks.values():
            status = getattr(task.status, "value", task.status)
            if status not in ("pending", "queued", "processing"):
                continue
            prefixes.add(str(task.task_id).replace("-", "_"))
            # /file_parse 等结果目录名不含 task_id：按 result_path 顶层目录保护
            rp = getattr(task, "result_path", None)
            if rp and root is not None:
                try:
                    rel = Path(rp).resolve().relative_to(root)
                    if rel.parts:
                        prefixes.add(rel.parts[0])
                except (ValueError, OSError):
                    pass
    except Exception:
        pass
    return prefixes


def plan_output_cleanup(
    output_dir: str | Path,
    settings: dict[str, Any],
    active_prefixes: set[str],
    now: datetime | None = None,
) -> dict[str, Any]:
    """计算应删除的结果目录 / 失败源文件（不落盘）。"""
    root = Path(output_dir)
    now = now or datetime.now()
    output_deadline = now - timedelta(days=settings["output_days"])
    failed_deadline = now - timedelta(days=settings["failed_days"])
    max_bytes = settings["output_max_gb"] * 1024**3

    if not root.is_dir():
        return {"dirs": [], "files": [], "total_bytes": 0, "skipped": []}

    dirs = []
    files = []
    skipped = []
    for entry in root.iterdir():
        try:
            stat = entry.stat()
        except OSError:
            continue
        mtime = datetime.fromtimestamp(stat.st_mtime)
        if entry.is_dir():
            # file_parse_* 与普通任务结果目录同等对待：受 output_days / output_max_gb 约束
            if any(entry.name.startswith(prefix) for prefix in active_prefixes):
                skipped.append(entry.name)
                continue
            dirs.append({
                "name": entry.name,
                "path": entry,
                "mtime": mtime,
                "size": _dir_size(entry),
            })
        elif entry.is_file():
            if mtime < failed_deadline:
                files.append({"name": entry.name, "path": entry, "mtime": mtime, "size": stat.st_size})

    delete_dirs = [item for item in dirs if item["mtime"] < output_deadline]
    remaining = [item for item in dirs if item not in delete_dirs]
    delete_bytes = sum(item["size"] for item in delete_dirs)
    # 配额：保留最新的目录，从最旧开始淘汰（先保留新结果，删不下的最旧目录）
    kept_bytes = 0
    for item in sorted(remaining, key=lambda item: item["mtime"], reverse=True):
        if kept_bytes + item["size"] <= max_bytes:
            kept_bytes += item["size"]
            continue
        delete_dirs.append(item)
        delete_bytes += item["size"]
    files_bytes = sum(item["size"] for item in files)

    return {
        "dirs": delete_dirs,
        "files": files,
        "delete_bytes": delete_bytes + files_bytes,
        "kept_bytes": kept_bytes,
        "usage_bytes": delete_bytes + files_bytes + kept_bytes,
        "skipped": skipped,
    }


def run_cleanup(output_dir: str | Path, task_manager, base_dir: str | Path, dry_run: bool = False) -> dict[str, Any]:
    """执行清理；返回报告。会同步移除 file_list 与已完成的任务记录。"""
    settings = load_settings(base_dir)
    plan = plan_output_cleanup(output_dir, settings, _active_prefixes(task_manager, output_dir))
    deleted_dirs = []
    deleted_files = []
    released = 0
    if not dry_run:
        for item in plan["dirs"]:
            shutil.rmtree(item["path"], ignore_errors=True)
            deleted_dirs.append(item["name"])
            released += item["size"]
        for item in plan["files"]:
            try:
                item["path"].unlink()
                deleted_files.append(item["name"])
                released += item["size"]
            except OSError:
                pass
        _prune_task_records(task_manager, base_dir, settings, deleted_dirs)

    report = {
        "ok": True,
        "dry_run": dry_run,
        "settings": settings,
        "deleted_dirs": deleted_dirs if not dry_run else [item["name"] for item in plan["dirs"]],
        "deleted_files": deleted_files if not dry_run else [item["name"] for item in plan["files"]],
        "skipped_active": plan["skipped"],
        "released_bytes": released if not dry_run else plan["delete_bytes"],
        "usage_bytes": plan["usage_bytes"],
    }
    logger.info(f"[retention] {report}")
    return report


def _prune_task_records(task_manager, base_dir: str | Path, settings: dict[str, Any], deleted_dirs: list[str]) -> None:
    """清理已结束且超过 task_days 的任务记录，以及对应 file_list 条目。"""
    try:
        from src.file.manager import load_server_file_list, save_server_file_list
    except Exception:
        return
    deadline = datetime.now() - timedelta(days=settings["task_days"])
    removed_ids = set()
    for task_id, task in list(getattr(task_manager, "tasks", {}).items()):
        status = getattr(task.status, "value", task.status)
        if status not in ("completed", "failed"):
            continue
        ended = getattr(task, "end_time", None) or getattr(task, "upload_time", None)
        if ended is None or ended >= deadline:
            continue
        task_manager.tasks.pop(task_id, None)
        removed_ids.add(task_id)
    for dir_name in deleted_dirs:
        for task_id in list(getattr(task_manager, "tasks", {}).keys()):
            if dir_name.startswith(str(task_id).replace("-", "_")):
                task_manager.tasks.pop(task_id, None)
                removed_ids.add(task_id)
    if not removed_ids:
        return
    try:
        entries = load_server_file_list()

        def _belongs_to_deleted_dir(entry) -> bool:
            task_id = str(entry.get("taskId") or "")
            if not task_id:
                return False
            prefix = task_id.replace("-", "_")
            return any(name.startswith(prefix) for name in deleted_dirs)

        kept = [
            e for e in entries
            if e.get("taskId") not in removed_ids and not _belongs_to_deleted_dir(e)
        ]
        if len(kept) != len(entries):
            save_server_file_list(kept)
    except Exception:
        pass
