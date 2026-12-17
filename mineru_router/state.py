"""路由状态与纯函数：选服务器、任务亲和、结果合并。"""
from __future__ import annotations

import re
import threading
import time
from urllib.parse import parse_qs, unquote

from .config import ServerSpec

ACTIVE_STATUSES = {"pending", "queued", "processing"}
TASK_PATH_RE = re.compile(r"^/api/task/([^/]+)(?:/|$)")
TASK_ID_PATH_RE = re.compile(r"^/download_progress/([^/]+)(?:/|$)")


def extract_task_id(path: str, query: str) -> str | None:
    if path == "/api/tasks":
        return None
    m = TASK_PATH_RE.match(path) or TASK_ID_PATH_RE.match(path)
    if m:
        return unquote(m.group(1))
    values = parse_qs(query).get("task_id") or []
    return values[0] if values and values[0] else None


def task_id_from_output_path(path: str, task_map: dict[str, str]) -> str | None:
    if not path.startswith("/output/raw/"):
        return None
    segment = unquote(path[len("/output/raw/"):]).split("/", 1)[0]
    for tid in task_map:
        if segment.startswith(tid.replace("-", "_")):
            return tid
    return None


def parse_task_ids(data: object) -> list[str]:
    if not isinstance(data, dict):
        return []
    ids: list[str] = []
    raw = data.get("task_ids")
    if isinstance(raw, list):
        ids.extend(x for x in raw if isinstance(x, str) and x)
    single = data.get("task_id")
    if isinstance(single, str) and single and single not in ids:
        ids.append(single)
    return ids


def merge_task_lists(lists: list[list]) -> list[dict]:
    merged: list[dict] = []
    seen: set[str] = set()
    for items in lists:
        for task in items:
            if not isinstance(task, dict):
                continue
            tid = task.get("task_id")
            if isinstance(tid, str) and tid:
                if tid in seen:
                    continue
                seen.add(tid)
            merged.append(task)
    return merged


def merge_file_lists(lists: list[list]) -> list[dict]:
    merged: list[dict] = []
    seen: set[str] = set()
    for items in lists:
        for entry in items:
            if not isinstance(entry, dict):
                continue
            key = str(entry.get("taskId") or entry.get("name") or "")
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            merged.append(entry)
    return merged


def aggregate_retention(payloads: list[dict]) -> dict | None:
    """合并各服务器 /api/retention 响应：设置取第一台，占用求和。"""
    valid = [p for p in payloads if isinstance(p, dict) and isinstance(p.get("settings"), dict)]
    if not valid:
        return None
    settings = dict(valid[0]["settings"])
    stats = {"dirs": 0, "files": 0, "bytes": 0}
    for p in valid:
        st = p.get("stats")
        if isinstance(st, dict):
            for key in ("dirs", "files", "bytes"):
                try:
                    stats[key] += int(st.get(key) or 0)
                except (TypeError, ValueError):
                    pass
    return {"settings": settings, "stats": stats}


class RouterState:
    def __init__(self, servers: list[ServerSpec], clock=time.time) -> None:
        self.servers = list(servers)
        self._clock = clock
        self._lock = threading.RLock()
        self.reserved: dict[str, int] = {s.id: 0 for s in servers}
        self.active: dict[str, int] = {s.id: 0 for s in servers}
        self.reachable: dict[str, bool] = {s.id: True for s in servers}
        self.last_poll_at: dict[str, float] = {s.id: 0.0 for s in servers}
        self.task_map: dict[str, str] = {}
        self._rr = -1

    def server(self, sid: str) -> ServerSpec | None:
        return next((s for s in self.servers if s.id == sid), None)

    def pick_server(self) -> ServerSpec:
        """选负载最低的服务器并预留一个提交名额；并发请求不会挤在同一台。"""
        with self._lock:
            n = len(self.servers)
            order = [self.servers[(self._rr + 1 + i) % n] for i in range(n)]
            best = min(
                order,
                key=lambda s: (self.active.get(s.id, 0) + self.reserved.get(s.id, 0)),
            )
            self.reserved[best.id] = self.reserved.get(best.id, 0) + 1
            self._rr = self.servers.index(best)
            return best

    def release_reservation(self, sid: str) -> None:
        with self._lock:
            self.reserved[sid] = max(0, self.reserved.get(sid, 0) - 1)

    def register_tasks(self, sid: str, task_ids: list[str]) -> None:
        with self._lock:
            for tid in task_ids:
                if tid:
                    self.task_map[tid] = sid
            if task_ids:
                self.active[sid] = self.active.get(sid, 0) + len(task_ids)

    def ingest_tasks(self, sid: str, tasks: list) -> None:
        active = 0
        with self._lock:
            for task in tasks:
                if not isinstance(task, dict):
                    continue
                tid = task.get("task_id")
                if isinstance(tid, str) and tid:
                    self.task_map[tid] = sid
                if str(task.get("status") or "") in ACTIVE_STATUSES:
                    active += 1
            self.active[sid] = active
            self.last_poll_at[sid] = self._clock()

    def mark_reachable(self, sid: str, ok: bool) -> None:
        with self._lock:
            self.reachable[sid] = ok

    def map_task(self, task_id: str, sid: str) -> None:
        if task_id:
            with self._lock:
                self.task_map[task_id] = sid

    def task_server(self, task_id: str) -> ServerSpec | None:
        with self._lock:
            sid = self.task_map.get(task_id)
        return self.server(sid) if sid else None

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "task_map_size": len(self.task_map),
                "servers": [
                    {
                        "id": s.id,
                        "name": s.name,
                        "url": s.url,
                        "reachable": self.reachable.get(s.id, False),
                        "active": self.active.get(s.id, 0),
                        "reserved": self.reserved.get(s.id, 0),
                        "last_poll_at": self.last_poll_at.get(s.id, 0.0),
                    }
                    for s in self.servers
                ],
            }
