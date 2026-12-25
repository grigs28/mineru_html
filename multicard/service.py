"""多卡调度核心：中心配置 → 按卡租约 → sleep/wake 加载 → 空闲单卡退租。"""
from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
import time
import zipfile
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any

import httpx

from .config import CardSpec, Settings, WorkerSpec
from .lease import AdoptError, Lease, LeaseClient, LeaseError, LeaseLost
from .placement import PlacementRejected, PlacementRequest, make_group_id, parse_placement_headers

ACTIVE_TASK_STATUSES = {"pending", "queued", "processing"}


class ServiceError(Exception):
    def __init__(self, code: str, status_code: int = 503, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code
        self.status_code = status_code
        self.message = message or code


@dataclass
class CardState:
    spec: CardSpec
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    model_state: str = "idle"  # idle / loading / ready / unloading / error
    lease: Lease | None = None
    tasks: dict[str, str] = field(default_factory=dict)
    task_since: dict[str, float] = field(default_factory=dict)
    task_last_seen: dict[str, float] = field(default_factory=dict)
    inflight: int = 0
    last_active: float = 0.0
    read_base_active: float = 0.0  # 最近一次真实工作活跃时间（只读续命上限基准）
    warm_check_at: float = 0.0  # loaded_hot 容器健康检查下次时间
    warm_releasing: bool = False  # 正在执行“只退租保留显存”释放中，短暂阻止同卡新 placement
    pending_adopts: int = 0  # 正在 adopt/安装租约的 placement 数，阻止并发 warm 退租
    lease_lost_pending: bool = False  # 租约丢失但仍有工作：禁止新准入/心跳 available=false，工作结束后清理
    next_try_at: float = 0.0
    renew_retry_at: float = 0.0
    release_retry_at: float = 0.0
    last_error: str | None = None
    activation_task: asyncio.Task | None = None
    tick_task: asyncio.Task | None = None
    reserved_by: object | None = None
    placement_refs: int = 0
    worker_inflight: list[int] = field(default_factory=list)  # 每模型实例在途请求（负载均衡）
    worker_loaded: list[bool] = field(default_factory=list)  # 每模型实例当前是否已加载
    worker_load_tasks: list[asyncio.Task | None] = field(default_factory=list)
    read_refs: int = 0  # 在途只读请求（任务详情/结果/ZIP 下载），期间不触发空闲卸载
    read_hold_started: float = 0.0  # 首个只读请求开始时间，用于限制最长推迟卸载时间
    yield_requested: bool = False
    yield_lease_id: str | None = None
    yield_lease_epoch: object | None = None
    yield_group_id: str | None = None
    yield_gpus: tuple[int, ...] = ()

    @property
    def active_tasks(self) -> int:
        return sum(1 for status in self.tasks.values() if status in ACTIVE_TASK_STATUSES)

    @property
    def running_tasks(self) -> int:
        """正在实际解析的任务数（engine status=processing）。"""
        return sum(1 for status in self.tasks.values() if status == "processing")

    @property
    def queued_tasks(self) -> int:
        """排队等待槽位的任务数（engine status=pending/queued）。"""
        return sum(1 for status in self.tasks.values() if status in ("pending", "queued"))

    @property
    def busy(self) -> int:
        return self.inflight + self.active_tasks

    def snapshot(self) -> dict[str, Any]:
        lease = self.lease
        return {
            "gpu": self.spec.gpu,
            "model_state": self.model_state,
            "active": self.running_tasks,
            "active_tasks": self.active_tasks,
            "running_tasks": self.running_tasks,
            "queued_tasks": self.queued_tasks,
            "inflight": self.inflight,
            "placement_refs": self.placement_refs,
            "read_refs": self.read_refs,
            "yield_requested": self.yield_requested,
            "lease": bool(lease),
            "lease_id": lease.lease_id if lease else None,
            "lease_epoch": lease.epoch if lease else None,
            "lease_expires_at": (None if (lease is None or lease.immortal) else lease.expires_at),
            "last_error": self.last_error,
        }


class ControlClient:
    """调用各卡 MinerU 容器的 /control/* 控制面。"""

    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._settings = settings
        kwargs: dict = {"timeout": None, "limits": httpx.Limits(max_connections=32, max_keepalive_connections=16)}
        if transport is not None:
            kwargs["transport"] = transport
        self._http = httpx.AsyncClient(**kwargs)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _post(self, spec: CardSpec, path: str, timeout: float) -> dict:
        r = await self._http.post(
            f"{spec.control_url}{path}",
            headers={"X-Control-Token": spec.control_token},
            timeout=httpx.Timeout(connect=5.0, read=timeout, write=30.0, pool=5.0),
        )
        if r.status_code >= 400:
            try:
                body = r.json()
            except Exception:
                body = {}
            raise RuntimeError(str(body.get("error") or f"HTTP {r.status_code}"))
        try:
            data = r.json()
        except Exception as exc:
            raise RuntimeError("控制面响应不是 JSON") from exc
        if not isinstance(data, dict):
            raise RuntimeError("控制面响应格式非法")
        return data

    async def load(self, spec: CardSpec) -> dict:
        data = await self._post(spec, "/control/load", self._settings.load_timeout_s + 10)
        if not data.get("ok"):
            raise RuntimeError(str(data.get("error") or "load_failed"))
        return data

    async def unload(self, spec: CardSpec) -> dict:
        data = await self._post(spec, "/control/unload", self._settings.unload_timeout_s + 10)
        if data.get("state") == "unloading" and data.get("ok"):
            # 异步卸载：轮询 health 直到完成
            deadline = time.time() + self._settings.unload_timeout_s
            while time.time() < deadline:
                await asyncio.sleep(1.0)
                health = await self.health(spec)
                if health.get("state") == "unloaded" and not health.get("model_loaded"):
                    return {"ok": True, "released": True, "gpu_mem_mb": health.get("gpu_mem_mb", 0)}
            raise RuntimeError("unload_timeout")
        if not data.get("ok"):
            raise RuntimeError(str(data.get("error") or "unload_failed"))
        return data

    async def health(self, spec: CardSpec) -> dict:
        r = await self._http.get(
            f"{spec.control_url}/control/health",
            headers={"X-Control-Token": spec.control_token},
            timeout=httpx.Timeout(connect=3.0, read=5.0, write=5.0, pool=3.0),
        )
        if r.status_code >= 400:
            raise RuntimeError(f"health HTTP {r.status_code}")
        data = r.json()
        if not isinstance(data, dict):
            raise RuntimeError("health 响应格式非法")
        return data


class MultiCardService:
    def __init__(
        self,
        cards: dict[int, CardSpec],
        settings: Settings,
        config_client,
        lease_client: LeaseClient,
        control_client: ControlClient,
        *,
        cleaner=None,
        clock=time.time,
    ) -> None:
        self.cards: dict[int, CardState] = {gpu: CardState(spec=spec) for gpu, spec in sorted(cards.items())}
        for card in self.cards.values():
            n = len(card.spec.worker_specs())
            card.worker_inflight = [0 for _ in range(n)]
            card.worker_loaded = [False for _ in range(n)]
            card.worker_load_tasks = [None for _ in range(n)]
        self.settings = settings
        self.config_client = config_client
        self.lease_client = lease_client
        self.control_client = control_client
        self.cleaner = cleaner
        self._clock = clock
        self._lock = asyncio.Lock()
        self._shutdown = asyncio.Event()
        self.config = config_client.last
        self.task_map: dict[str, int] = {}
        self.task_worker: dict[str, int] = {}  # task_id -> 所属模型实例下标（同卡多引擎）
        self.waiting = 0
        self._wait_seq = 0
        self._waiter_since: dict[int, float] = {}
        self._bg_tasks: list[asyncio.Task] = []
        self._api_http: httpx.AsyncClient | None = None
        self._heartbeat_error: str | None = None
        self.task_objects: dict[str, str] = {}
        self._task_object_urls: dict[str, str] = {}
        self.zip_objects: dict[str, str] = {}
        self._zip_object_urls: dict[str, str] = {}
        self.output_objects: dict[str, str] = {}
        self._output_object_urls: dict[str, str] = {}
        self.task_placements: dict[str, str] = {}
        self._report_pending: dict[str, str] = {}
        self._reported_status: dict[str, str] = {}
        self._object_to_tid: dict[str, str] = {}
        self._drop_after_report: set[str] = set()
        self._output_reg_pending: list[dict[str, str]] = []
        self._output_reg_seen: set[str] = set()
        self._task_output_top: dict[str, str] = {}
        self._object_lock = asyncio.Lock()
        # 宿主机持久化：任务元数据 + 对象映射，供停容器/重启后只读查询与下载
        self.task_records: dict[str, dict] = {}
        self._state_path: Path | None = Path(settings.state_file) if settings.state_file else None
        self._state_dirty = False
        self._state_last_save = 0.0
        self._push_pending: set[str] = set()
        self._push_inflight: set[str] = set()
        self._push_failures: dict[str, dict] = {}
        self._push_http: httpx.AsyncClient | None = None
        self._load_persisted_state()

    # ── 宿主机持久化 / 停容器只读辅助 ──────────────────────────
    def _load_persisted_state(self) -> None:
        path = self._state_path
        if path is None or not path.is_file():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(data, dict):
            return
        recs = data.get("task_records")
        if isinstance(recs, dict):
            for tid, rec in recs.items():
                if not isinstance(tid, str) or not isinstance(rec, dict):
                    continue
                task = rec.get("task")
                gpu = rec.get("gpu")
                if not isinstance(task, dict):
                    continue
                if isinstance(gpu, bool) or not isinstance(gpu, int) or gpu not in self.cards:
                    continue
                raw_worker = rec.get("worker", 0)
                worker = raw_worker if isinstance(raw_worker, int) and not isinstance(raw_worker, bool) else 0
                if worker < 0 or worker >= len(self.cards[gpu].spec.worker_specs()):
                    worker = 0
                loaded = {"task": dict(task), "gpu": gpu, "worker": worker,
                          "updated_at": float(rec.get("updated_at") or 0)}
                for extra in ("pushed", "push_state", "pushed_at"):
                    if extra in rec:
                        loaded[extra] = rec[extra]
                self.task_records[tid] = loaded
                self.task_map[tid] = gpu
                self.task_worker[tid] = worker
        for attr, key in (
            ("task_objects", "task_objects"),
            ("_task_object_urls", "task_object_urls"),
            ("zip_objects", "zip_objects"),
            ("_zip_object_urls", "zip_object_urls"),
            ("output_objects", "output_objects"),
            ("_output_object_urls", "output_object_urls"),
            ("_task_output_top", "task_output_top"),
        ):
            raw = data.get(key)
            if isinstance(raw, dict):
                target = getattr(self, attr)
                for k, v in raw.items():
                    if isinstance(k, str) and isinstance(v, str) and k and v:
                        target[k] = v
        for tid, oid in self.task_objects.items():
            self._object_to_tid[oid] = tid
        for tid, rec in self.task_records.items():
            st = str((rec.get("task") or {}).get("status") or "")
            if st:
                self._reported_status.setdefault(tid, st)

    def _persist_state(self, force: bool = False) -> None:
        if self._state_path is None:
            return
        now = time.monotonic()
        if not force and (not self._state_dirty or now - self._state_last_save < 1.0):
            return
        payload = {
            "task_records": self.task_records,
            "task_objects": self.task_objects,
            "task_object_urls": self._task_object_urls,
            "zip_objects": self.zip_objects,
            "zip_object_urls": self._zip_object_urls,
            "output_objects": self.output_objects,
            "output_object_urls": self._output_object_urls,
            "task_output_top": self._task_output_top,
        }
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_name(self._state_path.name + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.chmod(0o600)
            tmp.replace(self._state_path)
            self._state_dirty = False
            self._state_last_save = now
        except Exception:
            pass

    def task_record(self, tid: str) -> dict | None:
        rec = self.task_records.get(tid)
        if not isinstance(rec, dict):
            return None
        task = rec.get("task")
        return dict(task) if isinstance(task, dict) else None

    def _task_top_rel(self, tid: str) -> str:
        task = self.task_record(tid) or {}
        rel = str(task.get("result_path") or "").replace("\\", "/").strip()
        for prefix in ("./output/", "/app/output/", "output/", "/output/"):
            if rel.startswith(prefix):
                rel = rel[len(prefix):]
                break
        rel = rel.strip("/")
        if not rel:
            return ""
        top = rel.split("/", 1)[0]
        if not top or top in (".", "..") or not re.fullmatch(r"[A-Za-z0-9_.-]{1,200}", top):
            return ""
        return top

    def worker_specs(self, card: CardState | None = None, gpu: int | None = None) -> tuple[WorkerSpec, ...]:
        if card is None:
            card = self.cards.get(gpu) if gpu is not None else None
        return card.spec.worker_specs() if card is not None else ()

    def card_capacity(self, card: CardState) -> int:
        return card.spec.capacity(self.settings.workers)

    def _ordered_output_dirs(self, tid: str) -> list[Path]:
        rec = self.task_records.get(tid)
        if not isinstance(rec, dict):
            return []
        card = self.cards.get(rec.get("gpu"))
        if card is None:
            return []
        specs = card.spec.worker_specs()
        idx = self.task_worker.get(tid, rec.get("worker", 0))
        if not isinstance(idx, int) or isinstance(idx, bool) or idx < 0 or idx >= len(specs):
            idx = 0
        ordered = ([specs[idx]] if specs else []) + [sp for i, sp in enumerate(specs) if i != idx]
        roots: list[Path] = []
        for sp in ordered:
            if not sp.host_output_dir:
                continue
            try:
                roots.append(Path(sp.host_output_dir).resolve())
            except OSError:
                continue
        return roots

    def task_top_dir(self, tid: str) -> Path | None:
        top = self._task_top_rel(tid)
        if not top:
            return None
        for root in self._ordered_output_dirs(tid):
            try:
                target = (root / top).resolve()
                target.relative_to(root)
            except (OSError, ValueError):
                continue
            if target.exists():
                return target
        return None

    def task_output_root(self, tid: str) -> Path | None:
        roots = self._ordered_output_dirs(tid)
        if not roots:
            return None
        for root in roots:
            if root.exists():
                return root
        return roots[0]

    def output_top_known(self, top: str) -> bool:
        if not top:
            return False
        if top in self._task_output_top.values():
            return True
        for tid in self.task_records:
            if self._task_top_rel(tid) == top:
                return True
        return False

    def _ingest_configured(self) -> bool:
        return bool(self.settings.ingest_url and self.settings.ingest_token)

    def _task_result_rel(self, tid: str) -> str:
        task = self.task_record(tid) or {}
        rel = str(task.get("result_path") or "").replace("\\", "/").strip()
        for prefix in ("./output/", "/app/output/", "output/", "/output/"):
            if rel.startswith(prefix):
                rel = rel[len(prefix):]
                break
        rel = rel.strip("/")
        if not rel:
            return ""
        parts = rel.split("/")
        if any(p in ("", ".", "..") or "\\" in p for p in parts):
            return ""
        return rel

    def _has_pending_push(self, gpu: int) -> bool:
        if not self._ingest_configured():
            return False
        for source in (self._push_pending, self._push_inflight):
            for tid in source:
                rec = self.task_records.get(tid)
                if isinstance(rec, dict) and rec.get("gpu") == gpu and rec.get("pushed") is not True:
                    return True
        return False

    def _find_push_source(self, tid: str) -> Path | None:
        root = self.task_output_root(tid)
        rel = self._task_result_rel(tid)
        if root is None or not rel:
            return None
        try:
            result_dir = (root / rel).resolve()
            result_dir.relative_to(root)
        except (OSError, ValueError):
            return None
        src_dir = result_dir / "source"
        if not src_dir.is_dir():
            return None
        try:
            for item in sorted(src_dir.iterdir()):
                if item.is_file() and not item.is_symlink():
                    try:
                        item.resolve().relative_to(src_dir.resolve())
                    except (OSError, ValueError):
                        continue
                    return item
        except OSError:
            return None
        return None

    @staticmethod
    def _build_push_zip(result_dir: Path, rel: str) -> str | None:
        tmp_path = None
        try:
            fd, tmp_path = tempfile.mkstemp(prefix="mineru-push-", suffix=".zip")
            os.close(fd)
            base = result_dir.resolve()
            with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zf:
                if base.is_file():
                    zf.write(base, rel)
                else:
                    for item in sorted(base.rglob("*")):
                        if not item.is_file() or item.is_symlink():
                            continue
                        try:
                            resolved = item.resolve()
                            resolved.relative_to(base)
                        except (OSError, ValueError):
                            continue
                        zf.write(resolved, f"{rel}/{item.relative_to(base).as_posix()}")
            return tmp_path
        except Exception:
            if tmp_path and os.path.exists(tmp_path):
                os.unlink(tmp_path)
            return None

    async def _push_task_to_08(self, tid: str) -> tuple[bool, str | None]:
        rec = self.task_records.get(tid)
        if not isinstance(rec, dict):
            return False, "no_record"
        task = rec.get("task") if isinstance(rec.get("task"), dict) else {}
        status = str(task.get("status") or "").lower()
        if status not in ("completed", "failed"):
            return False, "not_terminal"
        rel = self._task_result_rel(tid)
        top = self._task_top_rel(tid)
        out_root = self.task_output_root(tid)
        result_dir = None
        if out_root is not None and rel:
            try:
                cand = (out_root / rel).resolve()
                cand.relative_to(out_root)
                if cand.exists():
                    result_dir = cand
            except (OSError, ValueError):
                result_dir = None
        zip_path = None
        source_path = self._find_push_source(tid)
        source_name = source_path.name if source_path else ""
        try:
            if status == "completed" and result_dir is not None and rel:
                zip_path = await asyncio.to_thread(self._build_push_zip, result_dir, rel)
                if not zip_path:
                    return False, "zip_failed"
            out_obj = self.output_objects.get(top) if top else None
            meta = dict(task)
            meta.update({
                "task_id": self.task_objects.get(tid) or tid,
                "local_id": tid,
                "object_id": self.task_objects.get(tid) or "",
                "zip_object_id": self.zip_objects.get(tid) or "",
                "output_object_id": out_obj or "",
                "output_top": top,
                "server_id": self.config.server_id,
                "result_rel": rel,
                "source_name": source_name,
            })
            if self._push_http is None:
                self._push_http = httpx.AsyncClient(
                    timeout=httpx.Timeout(self.settings.ingest_timeout_s),
                    follow_redirects=False,
                )
            fhs = []
            files = {}
            try:
                if zip_path:
                    fh = open(zip_path, "rb")
                    fhs.append(fh)
                    files["result"] = (f"{tid}.zip", fh, "application/zip")
                if source_path is not None:
                    fh2 = open(source_path, "rb")
                    fhs.append(fh2)
                    files["source"] = (source_name, fh2, "application/octet-stream")
                kwargs = {
                    "headers": {"X-Ingest-Token": self.settings.ingest_token},
                    "data": {"meta": json.dumps(meta, ensure_ascii=False)},
                }
                if files:
                    kwargs["files"] = files
                r = await self._push_http.post(self.settings.ingest_url, **kwargs)
            finally:
                for fh in fhs:
                    try:
                        fh.close()
                    except Exception:
                        pass
            if r.status_code != 200:
                return False, f"http_{r.status_code}"
            try:
                data = r.json()
            except Exception:
                return False, "bad_json"
            if not (isinstance(data, dict) and data.get("ok")):
                return False, "not_ok"
            return True, None
        except Exception as exc:  # noqa: BLE001
            return False, f"{type(exc).__name__}"
        finally:
            if zip_path and os.path.exists(zip_path):
                try:
                    os.unlink(zip_path)
                except OSError:
                    pass

    def _seed_push_pending(self) -> None:
        for tid, rec in self.task_records.items():
            if not isinstance(rec, dict):
                continue
            task = rec.get("task") if isinstance(rec.get("task"), dict) else {}
            status = str(task.get("status") or "").lower()
            if status in ("completed", "failed") and rec.get("pushed") is not True:
                self._push_pending.add(tid)

    async def _push_once(self) -> None:
        if not self._ingest_configured():
            return
        now = time.monotonic()
        async with self._lock:
            candidates = [
                tid for tid in self._push_pending
                if tid not in self._push_inflight
                and self.task_records.get(tid, {}).get("pushed") is not True
            ]
        for tid in candidates:
            failure = self._push_failures.get(tid)
            if failure and now < float(failure.get("next_try", 0)):
                continue
            async with self._lock:
                if tid in self._push_inflight:
                    continue
                self._push_inflight.add(tid)
            try:
                ok, err = await self._push_task_to_08(tid)
            except asyncio.CancelledError:
                async with self._lock:
                    self._push_inflight.discard(tid)
                raise
            if ok:
                async with self._lock:
                    rec = self.task_records.get(tid)
                    if isinstance(rec, dict):
                        rec["pushed"] = True
                        rec["push_state"] = "done"
                        rec["pushed_at"] = time.time()
                    self._push_pending.discard(tid)
                    self._push_failures.pop(tid, None)
                    self._state_dirty = True
                    gpu = rec.get("gpu") if isinstance(rec, dict) else None
                    if gpu in self.cards:
                        self._touch_active(self.cards[gpu])
                    self._push_inflight.discard(tid)
                self._persist_state(force=True)
            else:
                async with self._lock:
                    self._push_inflight.discard(tid)
                    prev = self._push_failures.get(tid) or {}
                    attempts = int(prev.get("attempts") or 0) + 1
                    delay = min(self.settings.ingest_retry_max_s, 2.0 ** min(attempts, 8))
                    self._push_failures[tid] = {
                        "attempts": attempts, "next_try": time.monotonic() + delay,
                    }

    async def _push_loop(self) -> None:
        while not self._shutdown.is_set():
            try:
                await self._push_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            try:
                await asyncio.sleep(1.0)
            except asyncio.CancelledError:
                raise

    def _prune_task_records_locked(self) -> None:
        max_records = max(100, int(self.settings.max_task_records))
        while len(self.task_records) > max_records:
            victim = None
            for tid, rec in self.task_records.items():
                if tid in self._report_pending:
                    continue
                if self._task_active_anywhere(tid):
                    continue
                if self._ingest_configured() and rec.get("pushed") is not True:
                    continue
                st = str((rec.get("task") or {}).get("status") or "")
                if st in ("completed", "failed") or tid in self._drop_after_report:
                    victim = tid
                    break
            if victim is None:
                break
            self.task_records.pop(victim, None)
            self.task_map.pop(victim, None)
            self.task_worker.pop(victim, None)
            self._forget_task_objects(victim)
            self._state_dirty = True

    # ── 生命周期 ────────────────────────────────────────────────
    def _worker_containers(self, card: CardState) -> list[str]:
        return [w.container for w in card.spec.worker_specs() if w.container]

    async def _container_running(self, container: str) -> bool | None:
        if not container:
            return None
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                "docker", "inspect", "--format", "{{.State.Running}}", "--", container,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
        except asyncio.CancelledError:
            if proc is not None and proc.returncode is None:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:  # noqa: BLE001
                    pass
            raise
        except Exception:  # noqa: BLE001
            if proc is not None and proc.returncode is None:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:  # noqa: BLE001
                    pass
            return None
        if proc is None or proc.returncode != 0:
            return False
        text = out.decode("utf-8", errors="replace").strip().lower()
        if text == "true":
            return True
        if text == "false":
            return False
        return None

    async def start(self) -> None:
        await self.refresh_config()
        # 启动对账：上次控制器异常退出可能残留已加载/加载中模型；
        # 先标记为 error 阻断调度，由 tick 确认卸载成功后再放回 idle。
        for card in self.cards.values():
            startup_error = None
            for worker in card.spec.worker_specs():
                try:
                    health = await self.control_client.health(worker)
                except Exception:
                    # 控制面不可达但容器仍在跑（可能是上次遗留的 warm 容器）：置 error 由 tick 清理
                    if worker.container and await self._container_running(worker.container) is True:
                        startup_error = "startup_cleanup: control_unreachable"
                        break
                    continue
                state = str(health.get("state") or "")
                if health.get("model_loaded") or (state and state != "unloaded"):
                    startup_error = f"startup_cleanup: state={state or 'unknown'}"
                    break
            if startup_error:
                card.model_state = "error"
                card.next_try_at = 0.0
                card.last_error = startup_error
        self._bg_tasks = [
            asyncio.create_task(self._config_loop(), name="mineru-ctrl-config"),
            asyncio.create_task(self._poll_loop(), name="mineru-ctrl-tasks"),
            asyncio.create_task(self._tick_loop(), name="mineru-ctrl-tick"),
        ]
        if self.settings.center_placement:
            self._bg_tasks.append(
                asyncio.create_task(self._heartbeat_loop(), name="mineru-ctrl-heartbeat")
            )
            self._bg_tasks.append(
                asyncio.create_task(self._report_loop(), name="mineru-ctrl-report")
            )
        if self._ingest_configured():
            self._seed_push_pending()
            self._bg_tasks.append(
                asyncio.create_task(self._push_loop(), name="mineru-ctrl-push")
            )

    async def stop(self) -> None:
        self._shutdown.set()
        for task in self._bg_tasks:
            task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        self._bg_tasks = []
        pending = []
        for card in self.cards.values():
            for task in (card.activation_task, card.tick_task):
                if task and not task.done():
                    task.cancel()
                    pending.append(task)
        if pending:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*pending, return_exceptions=True),
                    timeout=max(1.0, self.settings.shutdown_timeout_s),
                )
            except asyncio.TimeoutError:
                pass
        # 正常停止：确认模型卸载后再释放租约；卸载未确认时保留租约避免抢卡。
        for card in self.cards.values():
            await self._shutdown_card(card)

    async def _shutdown_card(self, card: CardState) -> None:
        async with card.lock:
            ok, err = await self._unload_model(card, timeout=self.settings.shutdown_timeout_s)
            lease = card.lease
            if lease is not None:
                if not ok:
                    async with self._lock:
                        card.last_error = f"shutdown_unload: {err}"
                    return
                released = await self._release_lease_safe(card, lease)
                async with self._lock:
                    if released:
                        card.lease = None
                        card.model_state = "idle"
                    else:
                        card.last_error = "lease_release_failed"

    async def _unload_model(self, card: CardState, timeout: float) -> tuple[bool, str | None]:
        errors: list[str] = []
        for worker in card.spec.worker_specs():
            try:
                health = await self.control_client.health(worker)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"health: {type(exc).__name__}")
                continue
            if health.get("state") == "unloaded" and not health.get("model_loaded"):
                continue
            if not health.get("model_loaded") and not health.get("state"):
                continue
            try:
                await asyncio.wait_for(self.control_client.unload(worker), timeout=timeout)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"unload: {type(exc).__name__}: {exc}")
        if errors:
            return False, "; ".join(errors)
        return True, None

    async def _restart_container(self, card: CardState) -> bool:
        """docker restart 该卡全部模型容器并等到控制面就绪且模型未加载。"""
        containers = self._worker_containers(card)
        if not containers:
            return False
        timeout = max(1.0, float(self.settings.full_release_timeout_s))
        for container in containers:
            proc = None
            try:
                proc = await asyncio.create_subprocess_exec(
                    "docker", "restart", "--", container,
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                )
                rc = await asyncio.wait_for(proc.wait(), timeout=timeout)
            except asyncio.CancelledError:
                if proc is not None and proc.returncode is None:
                    try:
                        proc.kill()
                        await proc.wait()
                    except Exception:  # noqa: BLE001
                        pass
                raise
            except asyncio.TimeoutError:
                if proc is not None and proc.returncode is None:
                    try:
                        proc.kill()
                        await proc.wait()
                    except Exception:  # noqa: BLE001
                        pass
                return False
            except Exception:  # noqa: BLE001
                return False
            if rc != 0:
                return False
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            all_ready = True
            for worker in card.spec.worker_specs():
                try:
                    health = await self.control_client.health(worker)
                    state = str(health.get("state") or "")
                    mem = health.get("gpu_mem_mb")
                    mem_ok = mem is None or (
                        isinstance(mem, (int, float)) and not isinstance(mem, bool) and mem <= 0
                    )
                    ok = (
                        health.get("ok") is True
                        and health.get("model_loaded") is False
                        and state == "unloaded"
                        and mem_ok
                    )
                except Exception:  # noqa: BLE001
                    ok = False
                if not ok:
                    all_ready = False
                    break
            if all_ready:
                return True
            await asyncio.sleep(1.0)
        return False

    async def _exec_capture(self, cmd: list[str], timeout: float = 10.0) -> tuple[int, str] | None:
        """执行命令并捕获 stdout；超时/取消时终止子进程；失败返回 None。"""
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=max(1.0, timeout))
            return proc.returncode, (out or b"").decode("utf-8", errors="replace")
        except asyncio.CancelledError:
            if proc is not None and proc.returncode is None:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:  # noqa: BLE001
                    pass
            raise
        except asyncio.TimeoutError:
            if proc is not None and proc.returncode is None:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:  # noqa: BLE001
                    pass
            return None
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _proc_cgroup(pid: int) -> str | None:
        try:
            return Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8")
        except OSError:
            return None

    async def _container_id(self, container: str) -> str | None:
        res = await self._exec_capture(
            ["docker", "inspect", "--format", "{{.Id}}", "--", container], timeout=10.0
        )
        if res is None:
            return None
        rc, out = res
        if rc != 0:
            return None
        cid = out.strip().lower()
        if len(cid) < 12 or len(cid) > 64 or any(ch not in "0123456789abcdef" for ch in cid):
            return None
        return cid

    async def _confirm_vram_released(self, card: CardState) -> bool:
        """确认该卡全部模型容器已停止且 nvidia-smi 计算进程中不再有属于它们的进程。"""
        containers = self._worker_containers(card)
        if not containers:
            return True
        cids: list[str] = []
        for container in containers:
            cid = await self._container_id(container)
            if not cid:
                return False
            res = await self._exec_capture(
                ["docker", "inspect", "--format", "{{.State.Running}}", "--", container], timeout=10.0
            )
            if res is None or res[0] != 0 or res[1].strip().lower() != "false":
                return False
            cids.append(cid.lower())
        apps = await self._exec_capture(
            ["nvidia-smi", "--query-compute-apps=pid,used_memory", "--format=csv,noheader"],
            timeout=10.0,
        )
        if apps is None or apps[0] != 0:
            return False
        for line in apps[1].splitlines():
            line = line.strip()
            if not line:
                continue
            parts = [x.strip() for x in line.split(",")]
            if len(parts) < 2 or not re.fullmatch(r"[0-9]+", parts[0]):
                return False
            cgroup = self._proc_cgroup(int(parts[0]))
            if cgroup is None:
                return False
            low = cgroup.lower()
            if any(cid in low for cid in cids):
                return False
        return True

    async def _stop_container(self, card: CardState) -> bool:
        """docker stop 该卡全部模型容器并确认显存已彻底释放。"""
        containers = self._worker_containers(card)
        if not containers:
            return False
        timeout = max(1.0, float(self.settings.full_release_timeout_s))
        for container in containers:
            # 已经停止的容器跳过 docker stop，避免把“未运行”当失败
            if await self._container_running(container) is False:
                continue
            proc = None
            try:
                proc = await asyncio.create_subprocess_exec(
                    "docker", "stop", "-t", "10", "--", container,
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                )
                rc = await asyncio.wait_for(proc.wait(), timeout=timeout)
            except asyncio.CancelledError:
                if proc is not None and proc.returncode is None:
                    try:
                        proc.kill()
                        await proc.wait()
                    except Exception:  # noqa: BLE001
                        pass
                raise
            except asyncio.TimeoutError:
                if proc is not None and proc.returncode is None:
                    try:
                        proc.kill()
                        await proc.wait()
                    except Exception:  # noqa: BLE001
                        pass
                return False
            except Exception:  # noqa: BLE001
                return False
            if rc != 0:
                return False
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if await self._confirm_vram_released(card):
                return True
            await asyncio.sleep(1.0)
        return False

    async def _start_container(self, card: CardState, worker: WorkerSpec | None = None) -> bool:
        """确保指定模型容器（默认全部）已运行（停机后首次接活时 docker start）。"""
        workers = (worker,) if worker is not None else (card.spec.worker_specs()[0],)
        containers = [w.container for w in workers if w.container]
        if not containers:
            return True
        timeout = max(1.0, float(self.settings.full_release_timeout_s))
        healthy_workers: set[int] = set()
        need_start: list[tuple[int, WorkerSpec]] = []
        for idx, worker in enumerate(workers):
            try:
                health = await self.control_client.health(worker)
                if health.get("ok") is True:
                    healthy_workers.add(idx)
                    continue
            except Exception:  # noqa: BLE001
                pass
            if not worker.container:
                return False
            need_start.append((idx, worker))
        if not need_start:
            return True
        for _idx, worker in need_start:
            container = worker.container
            proc = None
            try:
                proc = await asyncio.create_subprocess_exec(
                    "docker", "start", "--", container,
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                )
                rc = await asyncio.wait_for(proc.wait(), timeout=timeout)
            except asyncio.CancelledError:
                if proc is not None and proc.returncode is None:
                    try:
                        proc.kill()
                        await proc.wait()
                    except Exception:  # noqa: BLE001
                        pass
                raise
            except asyncio.TimeoutError:
                if proc is not None and proc.returncode is None:
                    try:
                        proc.kill()
                        await proc.wait()
                    except Exception:  # noqa: BLE001
                        pass
                return False
            except Exception:  # noqa: BLE001
                return False
            if rc != 0:
                return False
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            all_ready = True
            for idx, worker in need_start:
                try:
                    health = await self.control_client.health(worker)
                    state = str(health.get("state") or "")
                    ok = (
                        health.get("ok") is True
                        and health.get("model_loaded") is False
                        and state == "unloaded"
                    )
                except Exception:  # noqa: BLE001
                    ok = False
                if not ok:
                    all_ready = False
                    break
            if all_ready:
                return True
            await asyncio.sleep(1.0)
        return False

    async def _full_release_after_unload(self, card: CardState) -> tuple[bool, str | None]:
        """在模型已卸载后执行“全部释放显存”：停止该卡容器以清掉主进程 CUDA 上下文。"""
        if not self.settings.full_vram_release:
            return True, None
        if not self._worker_containers(card):
            # 未配置容器名无法停止/重启，只能完成控制面卸载
            return True, None
        if await self._stop_container(card):
            return True, None
        return False, "full_release_stop_failed"

    async def _unload_and_confirm_full(
        self, card: CardState, timeout: float, *, force_restart_on_fail: bool = False
    ) -> tuple[bool, str | None, bool]:
        """卸载并确认显存全部释放。返回 (ok, error, container_recycled)。"""
        ok, err = await self._unload_model(card, timeout=timeout)
        recycled = False
        if not ok and force_restart_on_fail and self._worker_containers(card):
            if self.settings.full_vram_release:
                # 全释放模式：直接停容器即可释放其全部显存（比 restart 更彻底）
                if await self._stop_container(card):
                    ok, err, recycled = True, None, True
            elif await self._restart_container(card):
                ok, err, recycled = True, None, True
        if not ok:
            return False, err, recycled
        if not recycled:
            ok, err = await self._full_release_after_unload(card)
            if not ok:
                return False, err, False
            recycled = bool(self.settings.full_vram_release and self._worker_containers(card))
        return True, None, recycled

    async def refresh_config(self):
        cfg = await self.config_client.fetch()
        async with self._lock:
            self.config = cfg
        return cfg

    def allowed_cards(self) -> list[CardState]:
        return [self.cards[g] for g in self.config.allowed_gpus if g in self.cards]

    # ── 请求取卡 ────────────────────────────────────────────────
    async def acquire_for_work(self, prefer_existing: bool = False) -> CardState:
        """为一个会触发模型工作的请求选卡并确保已加载。

        ``prefer_existing=True`` 用于 /api/queue/start 这类不新建任务的调用：
        已有就绪卡时直接复用，不因它正忙而额外扩容另一张卡。
        请求自己触发的加载会锁定该卡（reserved_by），直到交付给本请求或失败，
        避免并发时抢走别的请求正在加载的卡、把加载出来的卡闲置。
        """
        deadline = time.monotonic() + self.settings.work_wait_s
        self.waiting += 1
        self._wait_seq += 1
        wait_seq = self._wait_seq
        self._waiter_since[wait_seq] = self._clock()
        token = object()
        my_loading: CardState | None = None
        assigned = False
        try:
            while True:
                started: CardState | None = None
                async with self._lock:
                    allowed = self.allowed_cards()
                    if not allowed:
                        raise ServiceError("no_allowed_gpu", 503)
                    cap = self.settings.per_card_capacity
                    # 1) 本次请求自己加载的卡就绪后优先给本请求
                    if my_loading is not None:
                        if my_loading in allowed and my_loading.model_state == "loading":
                            started = my_loading  # 仅表示正在等自己的卡，不进入后续选卡
                        elif (
                            my_loading in allowed
                            and my_loading.model_state == "ready"
                            and my_loading.lease
                            and my_loading.busy < cap
                        ):
                            card = my_loading
                            card.reserved_by = None
                            card.inflight += 1
                            self._touch_active(card)
                            assigned = True
                            return card
                        else:
                            if my_loading.reserved_by is token:
                                my_loading.reserved_by = None
                            my_loading = None
                    if started is None:
                        if prefer_existing:
                            ready_existing = [
                                c for c in allowed
                                if c.model_state == "ready" and c.lease and c.reserved_by is None and not c.lease_lost_pending
                            ]
                            if ready_existing:
                                card = min(ready_existing, key=lambda c: (c.busy, c.spec.gpu))
                                card.inflight += 1
                                self._touch_active(card)
                                assigned = True
                                return card
                        spare = [
                            c for c in allowed
                            if c.model_state == "ready" and c.lease
                            and c.reserved_by is None and c.busy < cap and not c.lease_lost_pending
                        ]
                        if spare:
                            card = min(spare, key=lambda c: (c.busy, c.spec.gpu))
                            card.inflight += 1
                            self._touch_active(card)
                            assigned = True
                            return card
                        now = self._clock()
                        # 优先复用“模型仍在显存、已退租”的卡：只需重新拿租约，不冷加载
                        hot = [
                            c for c in allowed
                            if c.model_state == "loaded_hot" and c.lease is None
                            and c.reserved_by is None and now >= c.next_try_at
                        ]
                        idle = [
                            c for c in allowed
                            if c.model_state == "idle" and c.lease is None
                            and c.reserved_by is None and now >= c.next_try_at
                        ]
                        if hot or idle:
                            is_hot = bool(hot)
                            card = min(hot if is_hot else idle, key=lambda c: c.spec.gpu)
                            card.model_state = "loading"
                            card.reserved_by = token
                            card.last_error = None
                            card.activation_task = asyncio.create_task(
                                self._activate_card(card, hot=is_hot),
                                name=f"mineru-ctrl-load-{card.spec.gpu}",
                            )
                            my_loading = card
                            started = card
                        else:
                            loading = [c for c in allowed if c.model_state == "loading"]
                            ready = [
                                c for c in allowed
                                if c.model_state == "ready" and c.lease and c.reserved_by is None and not c.lease_lost_pending
                            ]
                            # 有其他卡正在加载时等它们；没有在加载且已有满负荷卡时，
                            # 把请求交给该卡由 MinerU 内部排队。
                            if ready and not loading:
                                card = min(ready, key=lambda c: (c.busy, c.spec.gpu))
                                card.inflight += 1
                                self._touch_active(card)
                                assigned = True
                                return card
                if time.monotonic() >= deadline:
                    raise ServiceError("lease_wait_timeout", 504)
                await asyncio.sleep(0.2)
        finally:
            if not assigned and my_loading is not None and my_loading.reserved_by is token:
                my_loading.reserved_by = None
            self._waiter_since.pop(wait_seq, None)
            self.waiting = max(0, self.waiting - 1)

    async def release_inflight(self, gpu: int) -> None:
        async with self._lock:
            card = self.cards.get(gpu)
            if not card:
                return
            card.inflight = max(0, card.inflight - 1)
            if card.busy == 0:
                self._touch_active(card)

    def _ensure_worker_lists(self, card: CardState) -> None:
        n = len(card.spec.worker_specs())
        if len(card.worker_inflight) != n:
            card.worker_inflight = [0 for _ in range(n)]
        if len(card.worker_loaded) != n:
            card.worker_loaded = [False for _ in range(n)]
        if len(card.worker_load_tasks) != n:
            card.worker_load_tasks = [None for _ in range(n)]
        # 兼容旧状态/测试直接设置 model_state=ready/loaded_hot：默认主模型已加载
        if n and not any(card.worker_loaded) and card.model_state in ("ready", "loaded_hot"):
            card.worker_loaded[0] = True

    def _loaded_worker_specs(self, card: CardState) -> list[WorkerSpec]:
        specs = card.spec.worker_specs()
        self._ensure_worker_lists(card)
        return [specs[i] for i in range(len(specs)) if card.worker_loaded[i]]

    def _worker_load_pending_locked(self, card: CardState) -> bool:
        return any(t is not None and not t.done() for t in card.worker_load_tasks)

    def _reset_worker_loaded_locked(self, card: CardState) -> None:
        self._ensure_worker_lists(card)
        n = len(card.spec.worker_specs())
        card.worker_loaded = [False for _ in range(n)]
        for task in card.worker_load_tasks:
            if task is not None and not task.done():
                task.cancel()
        card.worker_load_tasks = [None for _ in range(n)]

    def _worker_loads_locked(self, card: CardState) -> list[int]:
        specs = card.spec.worker_specs()
        n = len(specs)
        loads = [0] * n
        for tid, status in card.tasks.items():
            if status in ACTIVE_TASK_STATUSES:
                idx = self.task_worker.get(tid, 0)
                if not isinstance(idx, int) or isinstance(idx, bool) or idx < 0 or idx >= n:
                    idx = 0
                loads[idx] += 1
        for i in range(n):
            loads[i] += card.worker_inflight[i]
        return loads

    async def _activate_worker(self, card: CardState, idx: int) -> bool:
        """按需加载单个模型实例：第二模型必须等第一模型已经加载完成才启动加载。"""
        specs = card.spec.worker_specs()
        if idx < 0 or idx >= len(specs):
            return False
        worker = specs[idx]
        try:
            async with self._lock:
                self._ensure_worker_lists(card)
                if idx > 0 and not card.worker_loaded[0]:
                    return False
                if card.model_state not in ("ready", "loaded_hot"):
                    return False
            if worker.container:
                if not await self._start_container(card, worker=worker):
                    raise RuntimeError("container_start_failed")
            await self.control_client.load(worker)
            async with self._lock:
                if card.model_state not in ("ready", "loaded_hot"):
                    # 卡已被清理（极端并发）：卸载刚加载的实例
                    cleanup = True
                else:
                    cleanup = False
                    self._ensure_worker_lists(card)
                    card.worker_loaded[idx] = True
                    card.last_error = None
            if cleanup:
                try:
                    await asyncio.wait_for(self.control_client.unload(worker), timeout=30.0)
                except Exception:  # noqa: BLE001
                    pass
                return False
            return True
        except Exception as exc:  # noqa: BLE001
            try:
                await asyncio.wait_for(self.control_client.unload(worker), timeout=30.0)
            except Exception:  # noqa: BLE001
                pass
            async with self._lock:
                self._ensure_worker_lists(card)
                card.worker_loaded[idx] = False
                card.last_error = f"worker{idx}_load: {type(exc).__name__}: {exc}"
            return False

    async def ensure_worker_loaded(self, card: CardState, idx: int) -> bool:
        """确保指定模型实例已加载；同一实例并发触发只执行一次加载任务。"""
        specs = card.spec.worker_specs()
        if idx < 0 or idx >= len(specs):
            return False
        async with self._lock:
            self._ensure_worker_lists(card)
            if card.worker_loaded[idx]:
                return True
            if idx > 0 and not card.worker_loaded[0]:
                return False
            if card.model_state not in ("ready", "loaded_hot"):
                return False
            task = card.worker_load_tasks[idx]
            if task is None or task.done():
                task = asyncio.create_task(
                    self._activate_worker(card, idx),
                    name=f"mineru-ctrl-worker-{card.spec.gpu}-{idx}",
                )
                card.worker_load_tasks[idx] = task

        def _cleanup(done_task: asyncio.Task) -> None:
            if card.worker_load_tasks[idx] is done_task:
                card.worker_load_tasks[idx] = None

        task.add_done_callback(_cleanup)
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            pass
        async with self._lock:
            self._ensure_worker_lists(card)
            return bool(card.worker_loaded[idx])

    async def acquire_worker(self, card: CardState) -> int:
        """选择已加载实例；已加载实例满载时才按需加载下一个模型实例。"""
        specs = card.spec.worker_specs()
        n = len(specs)
        need_load_idx = None
        async with self._lock:
            self._ensure_worker_lists(card)
            if n <= 1:
                if n == 1 and not card.worker_loaded[0] and card.model_state in ("ready", "loaded_hot"):
                    # 单实例兼容路径：未标记 loaded 时视为已加载
                    card.worker_loaded[0] = True
                card.worker_inflight[0] += 1
                return 0
            loads = self._worker_loads_locked(card)
            caps = [max(1, int(w.concurrency)) for w in specs]
            # 1) 已加载且有空闲并发：优先使用已加载模型
            candidates = [i for i in range(n) if card.worker_loaded[i] and loads[i] < caps[i]]
            if candidates:
                idx = min(candidates, key=lambda i: (loads[i], i))
                card.worker_inflight[idx] += 1
                return idx
            # 2) 已加载模型都满了：选一个未加载模型并按需加载（第3个并发触发第二模型）
            unloaded = [i for i in range(n) if not card.worker_loaded[i] and loads[i] < caps[i]]
            if unloaded:
                idx = min(unloaded, key=lambda i: (loads[i], i))
                card.worker_inflight[idx] += 1
                need_load_idx = idx
            else:
                # 全部模型都满载（或正在加载中已占满）：交给负载最小的已加载实例排队
                loaded = [i for i in range(n) if card.worker_loaded[i]]
                pool = loaded or list(range(n))
                idx = min(pool, key=lambda i: (loads[i], i))
                card.worker_inflight[idx] += 1
                return idx
        if need_load_idx is not None:
            try:
                ok = await self.ensure_worker_loaded(card, need_load_idx)
            except BaseException:
                async with self._lock:
                    self._ensure_worker_lists(card)
                    card.worker_inflight[need_load_idx] = max(0, card.worker_inflight[need_load_idx] - 1)
                raise
            if not ok:
                async with self._lock:
                    self._ensure_worker_lists(card)
                    card.worker_inflight[need_load_idx] = max(0, card.worker_inflight[need_load_idx] - 1)
                raise ServiceError("worker_load_failed", 503)
            return need_load_idx
        return idx

    async def release_worker_inflight(self, gpu: int, worker: int) -> None:
        async with self._lock:
            card = self.cards.get(gpu)
            if not card or not (0 <= worker < len(card.worker_inflight)):
                return
            card.worker_inflight[worker] = max(0, card.worker_inflight[worker] - 1)

    async def register_tasks(self, gpu: int, task_ids: list[str], worker: int = 0) -> None:
        async with self._lock:
            card = self.cards.get(gpu)
            if not card:
                return
            n = len(card.spec.worker_specs())
            if worker < 0 or worker >= n:
                worker = 0
            now = self._clock()
            for tid in task_ids:
                if isinstance(tid, str) and tid:
                    self.task_map[tid] = gpu
                    self.task_worker[tid] = worker
                    card.tasks[tid] = "pending"
                    card.task_since[tid] = now
                    if tid not in self.task_records:
                        self.task_records[tid] = {
                            "task": {"task_id": tid, "status": "pending", "result_path": None},
                            "gpu": gpu, "worker": worker, "updated_at": now,
                        }
                        self._state_dirty = True
                    else:
                        rec = self.task_records[tid]
                        if rec.get("worker") != worker:
                            rec["worker"] = worker
                            self._state_dirty = True
            self._mark_work_active(card, now)
        self._persist_state(force=True)

    def card_for_task(self, task_id: str) -> CardState | None:
        gpu = self.task_map.get(task_id)
        return self.cards.get(gpu) if gpu is not None else None

    def map_task(self, task_id: str, gpu: int, worker: int | None = None) -> None:
        if task_id:
            self.task_map[task_id] = gpu
            if worker is not None:
                card = self.cards.get(gpu)
                n = len(card.spec.worker_specs()) if card else 0
                if n <= 0:
                    worker = 0
                elif worker < 0 or worker >= n:
                    worker = 0
                self.task_worker[task_id] = worker

    def worker_spec_for_task(self, task_id: str, card: CardState | None = None) -> WorkerSpec | None:
        if card is None:
            card = self.card_for_task(task_id)
        if card is None:
            return None
        specs = card.spec.worker_specs()
        if not specs:
            return None
        idx = self.task_worker.get(task_id, 0)
        if not isinstance(idx, int) or isinstance(idx, bool) or idx < 0 or idx >= len(specs):
            idx = 0
        return specs[idx]

    # ── 卡状态机 ────────────────────────────────────────────────
    async def _fail_activation(self, card: CardState, lease: Lease, message: str) -> None:
        """加载失败/取消后的收尾：先确认模型卸载，再决定是否释放租约。"""
        ok, err = await self._unload_model(card, timeout=min(self.settings.shutdown_timeout_s, 30.0))
        if ok and not self._shutdown.is_set():
            ok, err = await self._full_release_after_unload(card)
        now = self._clock()
        if ok:
            released = await self._release_lease_safe(card, lease)
            async with self._lock:
                card.lease = None if released else lease
                if released:
                    card.lease_lost_pending = False
                card.model_state = "idle"
                self._reset_worker_loaded_locked(card)
                card.next_try_at = now + self.settings.retry_backoff_s
                card.release_retry_at = now + max(1.0, self.settings.retry_backoff_s)
                card.last_error = message if released else f"{message}; lease_release_failed"
        else:
            # 模型未确认卸载：保留租约保护该卡，进入 error 由 tick 重试卸载+退租
            async with self._lock:
                card.lease = lease
                card.model_state = "error"
                card.next_try_at = now + max(2.0, self.settings.retry_backoff_s)
                card.last_error = f"{message}; {err}"

    async def _activate_card(
        self, card: CardState, hot: bool = False, preset_lease: Lease | None = None
    ) -> None:
        acquired: Lease | None = None
        fallback_state = "loaded_hot" if hot else "idle"
        try:
            async with card.lock:
                if preset_lease is not None:
                    acquired = preset_lease
                else:
                    try:
                        acquired = await self.lease_client.acquire(
                            card.spec.gpu, self.settings.lease_ttl_s, wait_s=1
                        )
                    except LeaseError as exc:
                        async with self._lock:
                            card.model_state = fallback_state
                            card.next_try_at = self._clock() + self.settings.retry_backoff_s
                            card.last_error = f"lease: {exc}"
                        return
                async with self._lock:
                    if card.lease is not None and (
                        card.lease.lease_id != acquired.lease_id or card.lease.epoch != acquired.epoch
                    ):
                        card.model_state = fallback_state
                        card.last_error = "lease_mismatch"
                        mismatch_acquired = acquired
                    else:
                        card.lease = acquired
                        card.lease_lost_pending = False
                        card.release_retry_at = 0.0
                        mismatch_acquired = None
                if mismatch_acquired is not None:
                    try:
                        await self.lease_client.release(mismatch_acquired)
                    except Exception:  # noqa: BLE001
                        pass
                    return
                if hot:
                    # 同域热复用：只校验此前已加载的模型实例（未加载的第二模型保持按需）
                    async with self._lock:
                        self._ensure_worker_lists(card)
                        if not any(card.worker_loaded) and card.spec.worker_specs():
                            # 兼容旧状态：warm 主模型至少是待校验候选，后续 health 校验失败会冷加载
                            card.worker_loaded[0] = True
                        loaded_specs = self._loaded_worker_specs(card)
                        first_loaded = bool(card.worker_loaded and card.worker_loaded[0])
                    if (
                        first_loaded and loaded_specs
                        and await self._warm_engine_ready(card, retries=3, workers=loaded_specs)
                        and await self._warm_foreign_clear(card)
                    ):
                        async with self._lock:
                            card.model_state = "ready"
                            card.release_retry_at = 0.0
                            self._mark_work_active(card)
                            card.last_error = None
                        return
                    # 不健康 warm：先完整卸载/停容器并核验，再走冷启动；失败保守保留租约进 error
                    ok, err, _ = await self._unload_and_confirm_full(
                        card,
                        timeout=self.settings.unload_timeout_s,
                        force_restart_on_fail=self.settings.unload_force_fallback,
                    )
                    if not ok:
                        await self._fail_activation(card, acquired, f"warm_cleanup: {err}")
                        acquired = None
                        return
                    async with self._lock:
                        self._reset_worker_loaded_locked(card)
                    # 完整卸载已完成：后续失败回落 idle，不再回到虚假 loaded_hot
                    fallback_state = "idle"
                if self.cleaner is not None and self.settings.cleanup_enabled:
                    try:
                        clean = await self.cleaner.clean(card.spec.gpu)
                    except Exception as exc:  # noqa: BLE001
                        clean = type("R", (), {"ok": False, "error": f"cleanup_error:{type(exc).__name__}"})()
                    if not clean.ok:
                        released = await self._release_lease_safe(card, acquired)
                        async with self._lock:
                            card.lease = None if released else acquired
                            if released:
                                card.lease_lost_pending = False
                            card.model_state = fallback_state if released else "error"
                            if released:
                                self._reset_worker_loaded_locked(card)
                            card.next_try_at = self._clock() + max(2.0, self.settings.retry_backoff_s)
                            card.last_error = f"cleanup: {clean.error}"
                        acquired = None
                        return
                workers = card.spec.worker_specs()
                primary = workers[0]
                # 冷加载/首次激活只加载第一个模型；第二个模型等第3个并发按需加载（且等第一个加载完成）
                if not await self._start_container(card):
                    await self._fail_activation(card, acquired, "container_start_failed")
                    acquired = None
                    return
                try:
                    await self.control_client.load(primary)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    await self._fail_activation(card, acquired, f"load: {type(exc).__name__}: {exc}")
                    acquired = None
                    return
                async with self._lock:
                    self._ensure_worker_lists(card)
                    card.worker_loaded = [i == 0 for i in range(len(workers))]
                    card.model_state = "ready"
                    self._mark_work_active(card)
                    card.last_error = None
        except asyncio.CancelledError:
            if acquired is not None:
                await self._fail_activation(card, acquired, "cancelled")
            else:
                async with self._lock:
                    if card.model_state == "loading":
                        card.model_state = fallback_state
                        card.next_try_at = self._clock() + self.settings.retry_backoff_s
                        card.last_error = "cancelled"
            raise
        except Exception as exc:  # noqa: BLE001
            if acquired is not None:
                await self._fail_activation(card, acquired, f"activate: {type(exc).__name__}")
            else:
                async with self._lock:
                    card.model_state = fallback_state
                    card.next_try_at = self._clock() + self.settings.retry_backoff_s
                    card.last_error = f"activate: {type(exc).__name__}"
        finally:
            async with self._lock:
                if card.model_state == "loading":
                    card.model_state = fallback_state
                    card.next_try_at = self._clock() + self.settings.retry_backoff_s

    async def _release_lease_safe(self, card: CardState, lease: Lease | None) -> bool:
        if lease is None:
            return True
        try:
            await self.lease_client.release(lease)
            return True
        except LeaseLost:
            # 中心已无该租约（过期/已释放）：本地视为已退租
            return True
        except Exception as exc:  # noqa: BLE001
            async with self._lock:
                card.last_error = f"release: {type(exc).__name__}"
            return False

    async def _unload_and_release(self, card: CardState, force: bool = False) -> bool:
        try:
            async with card.lock:
                async with self._lock:
                    if (
                        card.model_state != "ready"
                        or card.lease is None
                        or card.busy != 0
                        or card.placement_refs != 0
                        or self._read_block_active(card, self._clock())
                        or self._has_pending_push(card.spec.gpu)
                        or self._worker_load_pending_locked(card)
                    ):
                        return False
                    if not force and self._clock() - card.last_active < self.settings.idle_grace_s:
                        return False
                    card.model_state = "unloading"
                ok, err, _ = await self._unload_and_confirm_full(
                    card,
                    timeout=self.settings.unload_timeout_s,
                    force_restart_on_fail=self.settings.unload_force_fallback,
                )
                if not ok:
                    # 卸载/全释放未确认：保留租约阻断调度，由 error 重试直到成功再退租
                    async with self._lock:
                        card.model_state = "error"
                        card.next_try_at = self._clock() + max(2.0, self.settings.retry_backoff_s)
                        card.last_error = err
                    return False
                lease = card.lease
                released = await self._release_lease_safe(card, lease)
                async with self._lock:
                    card.model_state = "idle"
                    if released:
                        card.lease = None
                        card.lease_lost_pending = False
                        self._reset_worker_loaded_locked(card)
                        self._clear_yield_locked(card)
                        card.last_error = None
                    else:
                        card.last_error = "lease_release_failed"
                        card.release_retry_at = self._clock() + max(1.0, self.settings.retry_backoff_s)
                return released
        except asyncio.CancelledError:
            async with self._lock:
                if card.model_state == "unloading":
                    card.model_state = "error" if card.lease is not None else "idle"
                    card.next_try_at = self._clock() + max(2.0, self.settings.retry_backoff_s)
                    card.last_error = "cancelled"
            raise

    async def _warm_engine_ready(self, card: CardState, retries: int = 1,
                                 workers: list[WorkerSpec] | tuple[WorkerSpec, ...] | None = None) -> bool:
        """warm 复用/存活判断：指定模型实例（默认全部）均 loaded 才视为健康。"""
        attempts = max(1, int(retries))
        target_workers = list(workers) if workers is not None else list(card.spec.worker_specs())
        if not target_workers:
            return False
        for i in range(attempts):
            all_loaded = True
            for worker in target_workers:
                try:
                    health = await self.control_client.health(worker)
                except Exception:  # noqa: BLE001
                    health = None
                if not (
                    isinstance(health, dict)
                    and health.get("ok") is True
                    and health.get("model_loaded") is True
                    and str(health.get("state") or "") == "loaded"
                ):
                    all_loaded = False
                    break
            if all_loaded:
                return True
            if i + 1 < attempts:
                await asyncio.sleep(0.2)
        return False

    async def _warm_foreign_clear(self, card: CardState) -> bool:
        """热复用前确认目标 GPU 无其它进程残留（如 PA warm）；必要时清理目标卡。"""
        if self.cleaner is None or not self.settings.cleanup_enabled:
            return True
        threshold = int(self.settings.cleanup_threshold_mb)
        procs = None
        try:
            getter = getattr(self.cleaner, "gpu_processes", None)
            if callable(getter):
                procs = await getter(card.spec.gpu)
        except Exception:  # noqa: BLE001
            procs = None
        if procs is not None:
            try:
                other = sum(int(p.get("used_mb") or 0) for p in procs if not p.get("own"))
            except Exception:  # noqa: BLE001
                other = threshold + 1
            if other <= threshold:
                return True
        try:
            res = await self.cleaner.clean(card.spec.gpu)
        except Exception:  # noqa: BLE001
            return False
        return bool(getattr(res, "ok", False))

    async def _release_lease_keep_model(self, card: CardState) -> bool:
        """干完活退租但保留显存里的模型（loaded_hot）。"""
        async with card.lock:
            async with self._lock:
                if (
                    card.model_state != "ready"
                    or card.lease is None
                    or card.busy != 0
                    or self._read_block_active(card, self._clock())
                    or self._has_pending_push(card.spec.gpu)
                    or card.warm_releasing
                    or card.pending_adopts != 0
                    or card.placement_refs != 0
                    or card.reserved_by is not None
                    or self._worker_load_pending_locked(card)
                ):
                    return False
                lease = card.lease
                card.model_state = "loaded_hot"
                card.warm_releasing = True
            try:
                released = await self._release_lease_safe(card, lease)
                async with self._lock:
                    if released:
                        if card.lease is lease:
                            card.lease = None
                        card.lease_lost_pending = False
                        card.last_error = None
                        card.release_retry_at = 0.0
                        card.warm_check_at = self._clock() + 5.0
                    else:
                        card.release_retry_at = self._clock() + max(1.0, self.settings.retry_backoff_s)
                        card.last_error = "lease_release_failed"
                return released
            finally:
                async with self._lock:
                    card.warm_releasing = False

    async def _unload_model_only(self, card: CardState, force: bool = False) -> bool:
        """卸载已加载（可能未持租约）的卡；失败且允许时重启容器兜底。"""
        try:
            async with card.lock:
                async with self._lock:
                    if (
                        card.model_state not in ("ready", "loaded_hot")
                        or card.busy != 0
                        or self._read_block_active(card, self._clock())
                        or self._has_pending_push(card.spec.gpu)
                        or self._worker_load_pending_locked(card)
                        or (card.model_state == "loaded_hot" and card.lease is not None)
                    ):
                        return False
                    card.model_state = "unloading"
                ok, err, _ = await self._unload_and_confirm_full(
                    card,
                    timeout=self.settings.unload_timeout_s,
                    force_restart_on_fail=(force or self.settings.unload_force_fallback),
                )
                if not ok:
                    async with self._lock:
                        card.model_state = "error"
                        card.next_try_at = self._clock() + max(2.0, self.settings.retry_backoff_s)
                        card.last_error = err
                    return False
                lease = card.lease
                released = True
                if lease is not None:
                    released = await self._release_lease_safe(card, lease)
                async with self._lock:
                    card.model_state = "idle"
                    card.lease = None if released else lease
                    if released:
                        card.lease_lost_pending = False
                        self._reset_worker_loaded_locked(card)
                        self._clear_yield_locked(card)
                    card.next_try_at = 0.0
                    card.last_error = None if released else "lease_release_failed"
                    if not released:
                        card.release_retry_at = self._clock() + max(1.0, self.settings.retry_backoff_s)
                return released
        except asyncio.CancelledError:
            async with self._lock:
                if card.model_state == "unloading":
                    card.model_state = "error" if card.lease is not None else "idle"
                    card.next_try_at = self._clock() + max(2.0, self.settings.retry_backoff_s)
                    card.last_error = "cancelled"
            raise

    async def _force_restart_card(self, card: CardState) -> bool:
        return await self._restart_container(card)

    async def unload_all(self, force: bool = False, gpus: set[int] | None = None) -> tuple[int, dict[str, Any]]:
        """显式 unload 请求：全释放所有已加载卡并释放租约。

        忙/正在加载/有等待请求时直接 409，不取消激活任务、不打断在途工作。
        通过时在同一把调度锁内把所有待卸载卡置为 unloading，阻止新请求选到它们。
        ``force=True`` 或默认兜底时，控制面卸载失败会 docker restart 该卡容器强制释放。
        """
        if gpus is not None:
            cards = [c for c in self.cards.values() if c.spec.gpu in gpus]
        else:
            cards = list(self.cards.values())
        if not cards:
            return 200, {"ok": True, "cards": []}
        async with self._lock:
            now = self._clock()
            busy_gpus = [
                c.spec.gpu for c in cards
                if c.busy > 0
                or c.placement_refs > 0
                or c.reserved_by is not None
                or c.model_state in ("loading", "unloading")
                or (c.activation_task is not None and not c.activation_task.done())
                or self._read_block_active(c, now)
                or self._has_pending_push(c.spec.gpu)
                or self._worker_load_pending_locked(c)
            ]
            if busy_gpus or (gpus is None and self.waiting > 0):
                return 409, {
                    "ok": False, "error": "busy",
                    "busy_gpus": sorted(set(busy_gpus)),
                }
            targets: list[CardState] = []
            results: list[dict[str, Any]] = []
            for card in cards:
                if card.model_state == "idle" and card.lease is None:
                    results.append({"gpu": card.spec.gpu, "ok": True, "already": True})
                    continue
                card.model_state = "unloading"
                targets.append(card)

        for card in targets:
            async with card.lock:
                async with self._lock:
                    if card.busy != 0 or card.model_state != "unloading":
                        results.append({"gpu": card.spec.gpu, "ok": False, "error": "busy"})
                        continue
                ok, err, force_restarted = await self._unload_and_confirm_full(
                    card,
                    timeout=self.settings.unload_timeout_s,
                    force_restart_on_fail=(force or self.settings.unload_force_fallback),
                )
                if not ok:
                    async with self._lock:
                        card.model_state = "error"
                        card.next_try_at = self._clock() + max(2.0, self.settings.retry_backoff_s)
                        card.last_error = err
                    results.append({"gpu": card.spec.gpu, "ok": False, "error": err})
                    continue
                lease = card.lease
                released = True
                if lease is not None:
                    released = await self._release_lease_safe(card, lease)
                async with self._lock:
                    card.model_state = "idle"
                    card.lease = None if released else lease
                    if released:
                        card.lease_lost_pending = False
                    self._reset_worker_loaded_locked(card)
                    card.last_error = None if released else "lease_release_failed"
                    if not released:
                        card.release_retry_at = self._clock() + max(1.0, self.settings.retry_backoff_s)
                    card.next_try_at = 0.0
                results.append({
                    "gpu": card.spec.gpu, "ok": released, "released": released,
                    "force_restarted": force_restarted,
                    "error": None if released else "lease_release_failed",
                })
        results.sort(key=lambda r: r.get("gpu", 0))
        ok_all = all(r.get("ok") for r in results)
        return (200 if ok_all else 500), {"ok": ok_all, "cards": results}

    async def handle_lease_lost(self, card: CardState, lease: Lease) -> None:
        try:
            async with card.lock:
                async with self._lock:
                    if card.lease is not lease:
                        return
                    now = self._clock()
                    if (
                        card.busy != 0
                        or card.placement_refs != 0
                        or self._read_block_active(card, now)
                        or self._has_pending_push(card.spec.gpu)
                        or self._worker_load_pending_locked(card)
                    ):
                        # 正在工作的卡不得卸载显存/退租；禁止新准入并置 available=false，
                        # 待工作结束后的 tick 再清理
                        card.lease_lost_pending = True
                        card.renew_retry_at = now + max(1.0, self.settings.retry_backoff_s)
                        card.last_error = "lease_lost_busy"
                        return
                    card.model_state = "unloading"
                ok, err, _ = await self._unload_and_confirm_full(
                    card,
                    timeout=self.settings.unload_timeout_s,
                    force_restart_on_fail=self.settings.unload_force_fallback,
                )
                async with self._lock:
                    card.lease = None
                    card.lease_lost_pending = False
                    self._reset_worker_loaded_locked(card)
                    if ok:
                        card.model_state = "idle"
                        card.last_error = "lease_lost"
                    else:
                        # 模型未确认卸载：保持 error 阻断调度，tick 重试卸载
                        card.model_state = "error"
                        card.next_try_at = self._clock() + max(2.0, self.settings.retry_backoff_s)
                        card.last_error = f"lease_lost; {err}"
        except asyncio.CancelledError:
            async with self._lock:
                if card.model_state == "unloading":
                    card.model_state = "error"
                    card.next_try_at = self._clock() + max(2.0, self.settings.retry_backoff_s)
                    card.last_error = "cancelled"
            raise

    async def _retry_error_card(self, card: CardState, now: float) -> None:
        try:
            async with card.lock:
                async with self._lock:
                    if card.model_state != "error":
                        return
                    if now < card.next_try_at:
                        return
                    card.model_state = "unloading"
                ok, err, _ = await self._unload_and_confirm_full(
                    card,
                    timeout=self.settings.unload_timeout_s,
                    force_restart_on_fail=self.settings.unload_force_fallback,
                )
                if not ok:
                    async with self._lock:
                        card.model_state = "error"
                        card.next_try_at = self._clock() + max(2.0, self.settings.retry_backoff_s)
                        card.last_error = err
                    return
                lease = card.lease
                released = True
                if lease is not None:
                    released = await self._release_lease_safe(card, lease)
                async with self._lock:
                    card.lease = None if released else lease
                    card.model_state = "idle"
                    self._reset_worker_loaded_locked(card)
                    card.next_try_at = 0.0
                    if released:
                        card.last_error = None
                    else:
                        card.last_error = "lease_release_failed"
                        card.release_retry_at = self._clock() + max(1.0, self.settings.retry_backoff_s)
        except asyncio.CancelledError:
            async with self._lock:
                if card.model_state == "unloading":
                    card.model_state = "error"
                    card.next_try_at = self._clock() + max(2.0, self.settings.retry_backoff_s)
                    card.last_error = "cancelled"
            raise

    # ── 后台循环 ────────────────────────────────────────────────
    async def _config_loop(self) -> None:
        while not self._shutdown.is_set():
            await asyncio.sleep(self.settings.config_ttl_s)
            try:
                await self.refresh_config()
            except Exception:
                pass

    async def _poll_loop(self) -> None:
        while not self._shutdown.is_set():
            await asyncio.sleep(self.settings.task_poll_s)
            try:
                await self.poll_tasks_once()
            except Exception:
                pass

    async def poll_tasks_once(self) -> None:
        await asyncio.gather(
            *(self._poll_card(gpu, card) for gpu, card in list(self.cards.items())),
            return_exceptions=True,
        )

    async def _poll_card(self, gpu: int, card: CardState) -> None:
        items: list[tuple[int, dict]] = []
        ok_workers = 0
        for idx, worker in enumerate(card.spec.worker_specs()):
            try:
                r = await self.control_client_http_get(f"{worker.api_url}/api/tasks")
                data = r.json()
            except Exception:
                continue
            if not isinstance(data, list):
                continue
            ok_workers += 1
            for task in data:
                if isinstance(task, dict):
                    items.append((idx, task))
        if ok_workers == 0:
            return
        now = self._clock()
        stale_before = now - max(3.0, self.settings.task_poll_s * 3)
        force_persist = False
        async with self._lock:
            was_busy = card.busy
            seen: set[str] = set()
            for idx, task in items:
                tid = task.get("task_id")
                if not isinstance(tid, str) or not tid:
                    continue
                seen.add(tid)
                self.task_map[tid] = gpu
                self.task_worker[tid] = idx
                card.task_since.setdefault(tid, now)
                card.task_last_seen[tid] = now
                rec_task = dict(task)
                prev_rec = self.task_records.get(tid)
                prev_task = prev_rec.get("task") if isinstance(prev_rec, dict) else None
                if prev_task != rec_task or not isinstance(prev_rec, dict) or prev_rec.get("worker") != idx:
                    new_rec = dict(prev_rec) if isinstance(prev_rec, dict) else {}
                    new_rec.update({"task": rec_task, "gpu": gpu, "worker": idx, "updated_at": now})
                    self.task_records[tid] = new_rec
                    self._state_dirty = True
                    if str(rec_task.get("status") or "") in ("completed", "failed") and (
                        not isinstance(prev_task, dict) or prev_task.get("status") != rec_task.get("status")
                    ):
                        force_persist = True
                rec_now = self.task_records.get(tid)
                if (
                    self._ingest_configured()
                    and isinstance(rec_now, dict)
                    and rec_now.get("pushed") is not True
                    and str(rec_task.get("status") or "").lower() in ("completed", "failed")
                ):
                    self._push_pending.add(tid)
                status = str(task.get("status") or "")
                if status:
                    previous = card.tasks.get(tid)
                    card.tasks[tid] = status
                    if (
                        self.settings.center_placement
                        and status != previous
                        and tid in self.task_objects
                        and status != self._reported_status.get(tid)
                    ):
                        self._report_pending[tid] = status
                    if (
                        self.settings.center_placement
                        and status == "completed"
                        and tid in self.task_objects
                        and tid not in self._output_reg_seen
                        and tid not in {x["tid"] for x in self._output_reg_pending}
                    ):
                        top = self._output_top(str(task.get("result_path") or ""))
                        placement_id = self.task_placements.get(tid)
                        if top and placement_id:
                            self._output_reg_seen.add(tid)
                            self._output_reg_pending.append(
                                {"tid": tid, "top": top, "placement_id": placement_id}
                            )
            # 上游任务消失（如容器重启/任务被删）：超过缓冲时间后清掉，避免 busy 永远 >0
            for tid in list(card.tasks.keys()):
                if tid in seen:
                    continue
                last_seen = card.task_last_seen.get(tid, card.task_since.get(tid, 0.0))
                if last_seen <= stale_before:
                    card.tasks.pop(tid, None)
                    card.task_since.pop(tid, None)
                    card.task_last_seen.pop(tid, None)
                    still_active_elsewhere = any(
                        tid in other.tasks and other.tasks.get(tid) in ACTIVE_TASK_STATUSES
                        for other in self.cards.values()
                    )
                    rec = self.task_records.get(tid)
                    rec_task = rec.get("task") if isinstance(rec, dict) else None
                    has_details = isinstance(rec_task, dict) and bool(
                        rec_task.get("filename") or rec_task.get("result_path")
                    )
                    if isinstance(rec, dict) and has_details:
                        if str(rec_task.get("status") or "") in ACTIVE_TASK_STATUSES and not still_active_elsewhere:
                            rec_task = dict(rec_task)
                            rec_task["status"] = "failed"
                            rec_task["message"] = rec_task.get("message") or "任务中断"
                            rec["task"] = rec_task
                            rec["updated_at"] = now
                            self._state_dirty = True
                            force_persist = True
                    else:
                        # 无真实任务详情（仅上传占位/已删）：清占位与映射；有详情的记录保留供停容器只读
                        if isinstance(rec, dict):
                            self.task_records.pop(tid, None)
                            self._state_dirty = True
                        if self.task_map.get(tid) == gpu:
                            self.task_map.pop(tid, None)
                        self.task_worker.pop(tid, None)
                    if (
                        self.settings.center_placement
                        and tid in self.task_objects
                        and not still_active_elsewhere
                        and self._reported_status.get(tid) not in ("completed", "failed", "cancelled")
                        and self._report_pending.get(tid) not in ("completed", "failed", "cancelled")
                    ):
                        self._report_pending[tid] = "failed"
                        self._drop_after_report.add(tid)
            self._prune_task_records_locked()
            if card.busy > 0:
                self._mark_work_active(card, now)
            elif was_busy > 0:
                self._mark_work_active(card, now)
        self._persist_state(force=force_persist)

    async def control_client_http_get(self, url: str) -> httpx.Response:
        """任务轮询用的 GET（独立于 /control 客户端）。"""
        if self._api_http is None:
            self._api_http = httpx.AsyncClient(timeout=httpx.Timeout(connect=3.0, read=10.0, write=5.0, pool=3.0))
        return await self._api_http.get(url)

    async def _tick_loop(self) -> None:
        """每卡独立 tick 任务：某卡卸载/重启耗时不阻塞其它卡的续租与空闲释放。"""
        while not self._shutdown.is_set():
            await asyncio.sleep(0.5)
            now = self._clock()
            for card in list(self.cards.values()):
                task = card.tick_task
                if task is not None and not task.done():
                    continue
                card.tick_task = asyncio.create_task(
                    self._tick_card_isolated(card, now),
                    name=f"mineru-ctrl-tick-{card.spec.gpu}",
                )

    async def _tick_card_isolated(self, card: CardState, now: float) -> None:
        try:
            await self._tick_card(card, now)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            pass

    async def tick_once(self) -> None:
        now = self._clock()
        await asyncio.gather(
            *(self._tick_card(card, now) for card in list(self.cards.values())),
            return_exceptions=True,
        )

    def _clear_yield_locked(self, card: CardState) -> None:
        card.yield_requested = False
        card.yield_lease_id = None
        card.yield_lease_epoch = None
        card.yield_group_id = None
        card.yield_gpus = ()

    def _yield_active_for_card(self, card: CardState) -> bool:
        if not card.yield_requested:
            return False
        lease = card.lease
        if lease is None:
            return False
        if card.yield_lease_id:
            if lease.lease_id != card.yield_lease_id:
                return False
            if card.yield_lease_epoch is not None and lease.epoch != card.yield_lease_epoch:
                return False
            return True
        if card.yield_group_id:
            if lease.group_id != card.yield_group_id:
                return False
            if card.yield_gpus and card.spec.gpu not in card.yield_gpus:
                return False
            return True
        return False

    def _refresh_yield_locked(self, card: CardState) -> None:
        if card.yield_requested and not self._yield_active_for_card(card):
            self._clear_yield_locked(card)

    async def _tick_card(self, card: CardState, now: float) -> None:
        async with self._lock:
            self._refresh_yield_locked(card)
        lease = card.lease
        if card.model_state == "loaded_hot":
            if lease is not None:
                # 仅重试“上次退租失败”的租约；新 adoption 安装的租约不当遗留释放
                if card.release_retry_at <= 0 or now < card.release_retry_at:
                    return
                async with card.lock:
                    async with self._lock:
                        if (
                            card.model_state != "loaded_hot"
                            or card.lease is not lease
                            or card.release_retry_at <= 0
                            or card.warm_releasing
                            or card.pending_adopts != 0
                        ):
                            return
                        card.warm_releasing = True
                    try:
                        if await self._release_lease_safe(card, lease):
                            async with self._lock:
                                if card.lease is lease:
                                    card.lease = None
                                card.release_retry_at = 0.0
                                card.warm_check_at = self._clock() + 5.0
                            card.last_error = None
                        else:
                            async with self._lock:
                                card.release_retry_at = self._clock() + max(1.0, self.settings.retry_backoff_s)
                    finally:
                        async with self._lock:
                            card.warm_releasing = False
                return
            disallowed = card.spec.gpu not in set(self.config.allowed_gpus)
            if self._read_block_active(card, now) or self._has_pending_push(card.spec.gpu):
                return
            if now >= card.warm_check_at:
                card.warm_check_at = now + 5.0
                loaded_specs = self._loaded_worker_specs(card)
                if not loaded_specs or not await self._warm_engine_ready(
                    card, retries=3, workers=loaded_specs
                ):
                    # warm 容器被外部停止/损坏：完整清理并回 idle，避免虚假 warm
                    await self._unload_model_only(card, force=True)
                    return
            if disallowed or card.yield_requested:
                await self._unload_model_only(card, force=True)
            elif (
                self.settings.auto_unload
                and now - card.last_active >= self.settings.idle_grace_s
            ):
                await self._unload_model_only(card, force=disallowed)
            return
        # 退租失败/卸载失败后遗留租约：按退避重试 release（LeaseLost 视为已释放）
        if card.model_state == "idle":
            if lease is None or now < card.release_retry_at:
                return
            if await self._release_lease_safe(card, lease):
                async with self._lock:
                    if card.lease is lease:
                        card.lease = None
                    card.lease_lost_pending = False
                card.last_error = None
            else:
                card.release_retry_at = now + max(1.0, self.settings.retry_backoff_s)
            return

        if lease is not None:
            if card.lease_lost_pending:
                await self.handle_lease_lost(card, lease)
                return
            if not lease.immortal and lease.expires_at <= now:
                await self.handle_lease_lost(card, lease)
                return
            allowed = set(self.config.allowed_gpus)
            disallowed = card.spec.gpu not in allowed
            renew_at = lease.expires_at - lease.ttl_s * self.settings.lease_renew_ratio
            skip_renew = disallowed and card.busy == 0
            if not lease.immortal and not skip_renew and now >= renew_at and now >= card.renew_retry_at:
                try:
                    expires_at = await self.lease_client.renew(lease, self.settings.lease_ttl_s)
                    lease.expires_at = expires_at
                    card.renew_retry_at = 0.0
                except LeaseLost:
                    await self.handle_lease_lost(card, lease)
                    return
                except Exception as exc:  # noqa: BLE001
                    card.renew_retry_at = now + max(1.0, self.settings.retry_backoff_s)
                    async with self._lock:
                        card.last_error = f"renew: {type(exc).__name__}"

        if card.model_state == "error":
            await self._retry_error_card(card, now)
            return
        if (
            card.model_state == "ready"
            and lease is not None
            and card.busy == 0
            and card.placement_refs == 0
            and not self._read_block_active(card, now)
            and not self._has_pending_push(card.spec.gpu)
            and not self._worker_load_pending_locked(card)
        ):
            disallowed = card.spec.gpu not in set(self.config.allowed_gpus)
            if disallowed or card.yield_requested:
                await self._unload_and_release(card, force=True)
            elif (
                self.settings.auto_unload
                and now - card.last_active >= self.settings.idle_grace_s
            ):
                await self._unload_and_release(card, force=disallowed)
            elif (
                not self.settings.auto_unload
                and self.settings.auto_release_lease
                and now >= card.last_active + self.settings.lease_release_grace_s
            ):
                # 兼容旧模式（仅当关闭空闲自动卸载时）：退租但保留显存里的模型
                await self._release_lease_keep_model(card)

    async def aclose(self) -> None:
        await self.stop()
        await self.config_client.aclose()
        await self.lease_client.aclose()
        await self.control_client.aclose()
        if self._api_http is not None:
            await self._api_http.aclose()
            self._api_http = None
        if self._push_http is not None:
            await self._push_http.aclose()
            self._push_http = None

    # ── 只读请求在途/对象映射辅助 ─────────────────────────────
    def _mark_work_active(self, card: CardState, now: float | None = None) -> None:
        """确认真实工作/任务活跃：刷新空闲计时并重置只读续命上限基准。"""
        ts = self._clock() if now is None else now
        card.last_active = ts
        card.read_base_active = ts

    def _touch_active(self, card: CardState, now: float | None = None) -> None:
        """工作请求占用/释放只刷新空闲计时，不重置只读续命上限基准。"""
        card.last_active = self._clock() if now is None else now

    def _read_block_active(self, card: CardState, now: float) -> bool:
        """只读在途是否仍阻止卸载：同时受单次 read_hold_max_s 与基准+read_touch_max_s 上限约束。"""
        if card.read_refs <= 0:
            return False
        base = card.read_base_active
        if base <= 0:
            return False
        max_touch = max(0.0, float(self.settings.read_touch_max_s))
        if max_touch <= 0 or (now - base) >= max_touch:
            return False
        started = card.read_hold_started
        if started <= 0:
            return False
        return (now - started) < max(1.0, float(self.settings.read_hold_max_s))

    async def begin_read(self, gpu: int) -> None:
        async with self._lock:
            card = self.cards.get(gpu)
            if card is not None:
                if card.read_refs == 0:
                    card.read_hold_started = self._clock()
                card.read_refs += 1

    async def end_read(self, gpu: int, touch: bool = True) -> None:
        async with self._lock:
            card = self.cards.get(gpu)
            if card is not None:
                card.read_refs = max(0, card.read_refs - 1)
                if card.read_refs == 0:
                    card.read_hold_started = 0.0
                if touch:
                    base = card.read_base_active
                    if base > 0:
                        now = self._clock()
                        cap = base + max(0.0, float(self.settings.read_touch_max_s))
                        candidate = min(now, cap)
                        if candidate > card.last_active:
                            card.last_active = candidate

    async def resolve_object_reference(self, value: str) -> str | None:
        """中心重写后的对象定位值 → 本地任务 ID（支持全局 obj_ 或 zip local_id/top）。"""
        if not value:
            return None
        async with self._lock:
            for mapping in (self.task_objects, self.zip_objects):
                if value in mapping:
                    return value
            if value in self.task_records:
                return value
            for tid, top in self._task_output_top.items():
                if value == top or self.output_objects.get(top) == value:
                    return tid
            for tid in self.task_records:
                if self._task_top_rel(tid) == value:
                    return tid
        return await self.task_for_object_id(value)

    async def center_task_links(self, tid: str) -> dict[str, str]:
        """中心模式下任务详情附带的对象映射（供 08 定位 zip/output 对象）。"""
        if not self.settings.center_placement or not tid:
            return {}
        async with self._lock:
            links: dict[str, str] = {}
            task_oid = self.task_objects.get(tid)
            zip_oid = self.zip_objects.get(tid)
            top = self._task_output_top.get(tid)
            out_oid = self.output_objects.get(top) if top else None
            if task_oid:
                links["task_object_id"] = task_oid
            if zip_oid:
                links["zip_object_id"] = zip_oid
                links["zip_url"] = f"/ocr/mineru/api/download_zip?object_id={zip_oid}"
            if out_oid:
                links["output_object_id"] = out_oid
                links["output_url"] = f"/ocr/mineru/output/raw/{out_oid}"
                if top:
                    links["output_top"] = top
            return links

    async def task_for_object_id(self, oid: str) -> str | None:
        if not oid:
            return None
        async with self._lock:
            tid = self._object_to_tid.get(oid)
            if tid:
                return tid
            for tid, z in self.zip_objects.items():
                if z == oid:
                    return tid
            for tid, top in self._task_output_top.items():
                if self.output_objects.get(top) == oid:
                    return tid
        return None

    async def task_for_output_top(self, top: str) -> str | None:
        if not top:
            return None
        async with self._lock:
            for tid, v in self._task_output_top.items():
                if v == top:
                    return tid
            for tid in self.task_records:
                if self._task_top_rel(tid) == top:
                    return tid
        return None

    # ── 中心 placement / 心跳 / 对象注册 ───────────────────────
    async def register_placement_objects(self, placement_id: str, task_ids: list[str]) -> list[dict[str, str]]:
        """注册 upload 任务的 task + zip 全局对象，返回每任务的全局 ID/URL 映射。"""
        objects = []
        for tid in task_ids:
            objects.append({"kind": "task", "local_id": tid, "local_path": f"/api/task/{tid}", "status": "queued"})
            objects.append({
                "kind": "zip", "local_id": tid,
                "local_path": f"/api/download_zip?task_id={tid}", "status": "done",
            })
        async with self._object_lock:
            async with self._lock:
                for tid in task_ids:
                    existing_pid = self.task_placements.get(tid)
                    if existing_pid and existing_pid != placement_id:
                        raise LeaseError("object_ownership_conflict")
            returned = await self.lease_client.register_objects(placement_id, objects)
        by_key = {}
        for item in returned:
            if isinstance(item, dict) and item.get("local_id"):
                by_key[(str(item.get("kind") or ""), str(item.get("local_id")))] = item
        mapped: list[dict[str, str]] = []
        async with self._lock:
            for tid in task_ids:
                t_item = by_key.get(("task", tid)) or {}
                z_item = by_key.get(("zip", tid)) or {}
                t_oid = str(t_item.get("object_id") or "")
                t_url = str(t_item.get("url") or "")
                z_oid = str(z_item.get("object_id") or "")
                z_url = str(z_item.get("url") or "")
                if t_oid:
                    self.task_objects[tid] = t_oid
                    self._task_object_urls[tid] = t_url
                    self._object_to_tid[t_oid] = tid
                    self._reported_status[tid] = "queued"
                    self.task_placements[tid] = placement_id
                if z_oid:
                    self.zip_objects[tid] = z_oid
                    self._zip_object_urls[tid] = z_url
                mapped.append({
                    "local_id": tid, "object_id": t_oid, "url": t_url,
                    "zip_object_id": z_oid, "zip_url": z_url,
                })
        self._persist_state(force=True)
        return mapped

    def _forget_task_objects(self, tid: str) -> None:
        oid = self.task_objects.pop(tid, None)
        if oid:
            self._object_to_tid.pop(oid, None)
        self._task_object_urls.pop(tid, None)
        self.zip_objects.pop(tid, None)
        self._zip_object_urls.pop(tid, None)
        self.task_placements.pop(tid, None)
        self._report_pending.pop(tid, None)
        self._reported_status.pop(tid, None)
        self._drop_after_report.discard(tid)
        self._output_reg_seen.discard(tid)
        self._output_reg_pending = [x for x in self._output_reg_pending if x.get("tid") != tid]
        self._state_dirty = True
        top = self._task_output_top.pop(tid, None)
        if top and not any(v == top for v in self._task_output_top.values()) and not any(
            x.get("top") == top for x in self._output_reg_pending
        ):
            self.output_objects.pop(top, None)
            self._output_object_urls.pop(top, None)

    def _task_active_anywhere(self, tid: str) -> bool:
        return any(
            card.tasks.get(tid) in ACTIVE_TASK_STATUSES for card in self.cards.values()
        )

    def _prune_task_objects(self, max_items: int = 5000) -> None:
        # 有界保留：只淘汰已上报终态且当前无活动任务引用的最早映射
        while len(self.task_objects) > max_items:
            victim = None
            for tid in self.task_objects:
                if tid in self._report_pending:
                    continue
                if self._task_active_anywhere(tid):
                    continue
                terminal = self._reported_status.get(tid) in ("completed", "failed", "cancelled")
                if terminal or tid in self._drop_after_report:
                    victim = tid
                    break
            if victim is None:
                break
            self._forget_task_objects(victim)

    @staticmethod
    def _output_top(result_path: str) -> str:
        rel = str(result_path or "").replace("\\", "/")
        for prefix in ("./output/", "/app/output/", "output/", "/output/"):
            if rel.startswith(prefix):
                rel = rel[len(prefix):]
                break
        rel = rel.strip("/")
        if not rel:
            return ""
        top = rel.split("/", 1)[0]
        if not top or top in (".", "..") or "/" in top or not re.fullmatch(r"[A-Za-z0-9_.-]{1,200}", top):
            return ""
        return top

    async def _flush_reports_and_objects(self) -> None:
        async with self._lock:
            pending = list(self._report_pending.items())[:100]
            out_pending = list(self._output_reg_pending)
        if pending:
            objects = []
            for tid, status in pending:
                oid = self.task_objects.get(tid)
                if not oid:
                    continue
                objects.append({"object_id": oid, "status": status, "local_path": f"/api/task/{tid}"})
            if objects:
                try:
                    ok = await self.lease_client.report_objects(objects)
                except Exception:  # noqa: BLE001
                    ok = False
                if ok:
                    async with self._lock:
                        for item in objects:
                            tid = self._object_to_tid.get(item["object_id"])
                            if tid is None:
                                continue
                            if self._report_pending.get(tid) == item["status"]:
                                self._report_pending.pop(tid, None)
                            self._reported_status[tid] = item["status"]
                        for tid in list(self._drop_after_report):
                            if tid not in self._report_pending:
                                self._forget_task_objects(tid)
                        self._prune_task_objects()
        for item in out_pending:
            tid = item["tid"]
            top = item["top"]
            placement_id = item["placement_id"]
            async with self._lock:
                owner = self.task_placements.get(tid)
            if not owner or owner != placement_id:
                async with self._lock:
                    self._output_reg_pending = [x for x in self._output_reg_pending if x is not item]
                    self._output_reg_seen.add(tid)
                continue
            obj = {"kind": "output", "local_id": top, "local_path": f"/output/raw/{top}", "status": "done"}
            try:
                async with self._object_lock:
                    returned = await self.lease_client.register_objects(placement_id, [obj])
            except Exception:  # noqa: BLE001
                returned = []
            async with self._lock:
                self._output_reg_pending = [x for x in self._output_reg_pending if x is not item]
                self._output_reg_seen.add(tid)
                for r_obj in returned or []:
                    if isinstance(r_obj, dict) and r_obj.get("local_id") == top and r_obj.get("object_id"):
                        self.output_objects[top] = str(r_obj["object_id"])
                        self._output_object_urls[top] = str(r_obj.get("url") or "")
                        self._task_output_top[tid] = top
                        self._state_dirty = True
                        self._persist_state(force=True)

    async def _report_loop(self) -> None:
        while not self._shutdown.is_set():
            try:
                await self._flush_reports_and_objects()
                self._persist_state()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                pass
            try:
                await asyncio.sleep(1.0)
            except asyncio.CancelledError:
                raise

    def heartbeat_models(self) -> list[dict[str, Any]]:
        """按中心契约生成本节点全部卡的 models[] 心跳（每卡一行）。"""
        now = self._clock()
        allowed = set(self.config.allowed_gpus)
        models: list[dict[str, Any]] = []
        for gpu, card in sorted(self.cards.items()):
            queued_times = [
                card.task_since.get(tid, now)
                for tid, status in card.tasks.items()
                if status in ("pending", "queued")
            ]
            oldest_wait = max(0.0, now - min(queued_times)) if queued_times else 0.0
            loaded = card.model_state in ("ready", "loaded_hot")
            available = (
                gpu in allowed
                and card.model_state not in ("loading", "unloading", "error")
                and not self._yield_active_for_card(card)
                and not card.lease_lost_pending
            )
            models.append({
                "model": self.settings.engine,
                "group_id": make_group_id(self.settings.domain, [gpu]),
                "active": int(card.running_tasks),
                "queue": int(card.queued_tasks),
                "oldest_wait_s": round(oldest_wait, 3),
                "workers": int(self.card_capacity(card)),
                "available": bool(available),
                "loaded": bool(loaded),
                "actual_gpus": [gpu] if loaded else [],
                "placement_adopt": 1,
                "center_placement": 1,
            })
        return models

    async def _handle_yield_leases(self, items) -> None:
        """处理中心 yield_leases：停止新 placement，等在途/引用归零后释放该租约。"""
        if not isinstance(items, list) or not items:
            return
        async with self._lock:
            for item in items:
                if not isinstance(item, dict):
                    continue
                lid = str(item.get("lease_id") or "")
                gid = str(item.get("group_id") or "")
                epoch = item.get("epoch")
                gpus = item.get("gpus") if isinstance(item.get("gpus"), list) else []
                for card in self.cards.values():
                    lease = card.lease
                    if lease is None:
                        continue
                    by_id = bool(lid) and lease.lease_id == lid and (
                        epoch is None or lease.epoch == epoch
                    )
                    by_group = (
                        not by_id and bool(gid) and lease.group_id == gid
                        and (not gpus or card.spec.gpu in gpus)
                    )
                    if by_id or by_group:
                        card.yield_requested = True
                        card.yield_lease_id = lid or None
                        card.yield_lease_epoch = epoch if lid else None
                        card.yield_group_id = gid or None
                        card.yield_gpus = tuple(int(g) for g in gpus if isinstance(g, int) and not isinstance(g, bool))

    async def _heartbeat_loop(self) -> None:
        while not self._shutdown.is_set():
            try:
                data = await self.lease_client.heartbeat(self.settings.domain, self.heartbeat_models())
                await self._handle_yield_leases(data.get("yield_leases") if isinstance(data, dict) else None)
                async with self._lock:
                    self._heartbeat_error = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                async with self._lock:
                    self._heartbeat_error = f"heartbeat: {type(exc).__name__}"
            try:
                await asyncio.sleep(self.settings.heartbeat_interval_s)
            except asyncio.CancelledError:
                raise

    async def acquire_for_placed_work(self, headers) -> CardState:
        """中心 placement 模式：校验受信头 → adopt → 在指定卡上排队/加载，返回已占名额的卡。"""
        req: PlacementRequest = parse_placement_headers(
            headers,
            domain=self.settings.domain,
            expected_model=self.settings.engine,
            known_gpus=set(self.cards),
            allowed_gpus=self.config.allowed_gpus,
            workers={g: self.card_capacity(c) for g, c in self.cards.items()},
            mem_budget_mb=self.settings.mem_budget_mb,
        )
        card = self.cards[req.gpu]
        # 热退租释放租约进行中：短暂等待完成；同一把锁内复查准入条件并登记 pending_adopts，
        # 与 _release_lease_keep_model 的 warm_releasing/pending_adopts 检查互斥
        release_deadline = time.monotonic() + 5.0
        while True:
            async with self._lock:
                self._refresh_yield_locked(card)
                if self._yield_active_for_card(card):
                    raise PlacementRejected(503, req.placement_id, "yielding")
                if card.lease_lost_pending:
                    raise PlacementRejected(503, req.placement_id, "lease_lost")
                if card.busy >= self.settings.max_queue_per_card:
                    raise PlacementRejected(429, req.placement_id, "queue_full")
                if not card.warm_releasing:
                    card.pending_adopts += 1
                    break
            if time.monotonic() >= release_deadline:
                raise PlacementRejected(503, req.placement_id, "warm_releasing")
            await asyncio.sleep(0.05)
        hold_pending_adopt = False
        try:
            try:
                data = await self.lease_client.adopt(req.adopt_body())
            except AdoptError as exc:
                st = exc.center_status
                if st in (400, 404, 409, 410):
                    raise PlacementRejected(400, req.placement_id, exc.reason)
                if st == 429:
                    raise PlacementRejected(429, req.placement_id, exc.reason)
                if st == 503:
                    raise PlacementRejected(503, req.placement_id, exc.reason)
                raise ServiceError("adopt_unknown", 503, exc.reason)
            except Exception as exc:  # noqa: BLE001
                raise ServiceError("adopt_unknown", 503, type(exc).__name__)
            expires_at = float(data.get("expires_at") or 0.0)
            adopted = Lease(
                gpu=req.gpu,
                lease_id=str(data.get("lease_id") or ""),
                epoch=data.get("epoch"),
                expires_at=expires_at,
                ttl_s=int(self.settings.lease_ttl_s),
                group_id=req.group_id,
                immortal=(expires_at == 0.0),
            )
            if not adopted.lease_id or isinstance(adopted.epoch, bool) or not isinstance(adopted.epoch, (int, str)):
                raise ServiceError("adopt_response_invalid", 503)

            # 安装 adopted 租约：只安装一次；后续若被 tick/fail 清理则视为租约丢失，不再重装
            installed = False
            mismatch = False
            yielded_after_adopt = False
            lost_after_adopt = False
            lease_obj: Lease | None = None
            async with self._lock:
                self._refresh_yield_locked(card)
                if self._yield_active_for_card(card):
                    yielded_after_adopt = True
                    lease_obj = card.lease
                elif card.lease_lost_pending:
                    # adopt 期间旧租约丢失且卡仍忙碌：不得安装/接入新租约
                    lost_after_adopt = True
                    lease_obj = card.lease
                elif card.lease is None:
                    card.lease = adopted
                    card.lease_lost_pending = False
                    installed = True
                    lease_obj = adopted
                elif card.lease.lease_id == adopted.lease_id and card.lease.epoch == adopted.epoch:
                    lease_obj = card.lease
                else:
                    mismatch = True
            if yielded_after_adopt:
                # adopt 期间收到 yield：不安装/不复用；若 adopt 是独立新租约则归还
                if adopted.lease_id != (lease_obj.lease_id if lease_obj else None) or (
                    lease_obj is not None and adopted.epoch != lease_obj.epoch
                ):
                    try:
                        await self.lease_client.release(adopted)
                    except Exception:  # noqa: BLE001
                        pass
                raise ServiceError("yielding", 503)
            if lost_after_adopt:
                # adopt 期间进入 lease_lost_pending：拒绝接入；若 adopt 是独立新租约则归还
                if adopted.lease_id != (lease_obj.lease_id if lease_obj else None) or (
                    lease_obj is not None and adopted.epoch != lease_obj.epoch
                ):
                    try:
                        await self.lease_client.release(adopted)
                    except Exception:  # noqa: BLE001
                        pass
                raise PlacementRejected(503, req.placement_id, "lease_lost")
            if mismatch:
                # adopt 返回了与本地既有租约不同的 lease/epoch：不覆盖，尽力归还未安装的新租约
                try:
                    await self.lease_client.release(adopted)
                except Exception:  # noqa: BLE001
                    pass
                raise ServiceError("lease_mismatch", 503)
            # adopt/安装成功后继续保持 pending_adopts，直到本 placement 真正拿到名额
            hold_pending_adopt = True
        finally:
            if not hold_pending_adopt:
                async with self._lock:
                    card.pending_adopts = max(0, card.pending_adopts - 1)

        token = object()
        deadline = time.monotonic() + self.settings.work_wait_s
        self.waiting += 1
        self._wait_seq += 1
        wait_seq = self._wait_seq
        self._waiter_since[wait_seq] = self._clock()
        my_loading: CardState | None = None
        assigned = False

        async def _release_if_unused():
            if not installed or lease_obj is None:
                return
            claimed = False
            async with self._lock:
                if (
                    card.lease is lease_obj
                    and card.placement_refs == 0
                    and card.busy == 0
                    and card.model_state == "idle"
                    and (card.activation_task is None or card.activation_task.done())
                ):
                    # 先占住状态阻止新准入，释放成功后才清 lease（避免 TOCTOU）
                    card.model_state = "unloading"
                    claimed = True
            if not claimed:
                return
            released = False
            cancelled = False
            rel_task = asyncio.create_task(self.lease_client.release(lease_obj))
            try:
                await asyncio.shield(rel_task)
                released = True
            except LeaseLost:
                released = True
            except asyncio.CancelledError:
                cancelled = True
                try:
                    await rel_task
                    released = True
                except LeaseLost:
                    released = True
                except Exception:  # noqa: BLE001
                    released = False
            except Exception:  # noqa: BLE001
                released = False
            async with self._lock:
                card.model_state = "idle"
                if released:
                    if card.lease is lease_obj:
                        card.lease = None
                        self._clear_yield_locked(card)
                else:
                    if card.lease is lease_obj:
                        card.release_retry_at = self._clock() + max(1.0, self.settings.retry_backoff_s)
                        card.last_error = "lease_release_failed"
            if cancelled:
                raise asyncio.CancelledError()

        try:
            while True:
                async with self._lock:
                    self._refresh_yield_locked(card)
                    if self._yield_active_for_card(card):
                        raise ServiceError("yielding", 503)
                    if card.lease_lost_pending:
                        raise ServiceError("lease_lost", 503)
                    if (
                        card.lease is None
                        or card.lease.lease_id != adopted.lease_id
                        or card.lease.epoch != adopted.epoch
                    ):
                        # 租约已被并发 fail/tick 路径清理或替换：不得再用旧租约激活
                        raise ServiceError("lease_lost", 503)
                    if my_loading is not None:
                        if card.model_state == "ready" and card.lease is not None:
                            card.reserved_by = None
                            card.inflight += 1
                            card.placement_refs += 1
                            self._touch_active(card)
                            assigned = True
                            return card
                        if card.model_state in ("idle", "loaded_hot", "error"):
                            if card.reserved_by is token:
                                card.reserved_by = None
                            my_loading = None
                            raise ServiceError("card_unavailable", 503)
                    else:
                        if card.model_state == "ready" and card.lease is not None:
                            card.inflight += 1
                            card.placement_refs += 1
                            self._touch_active(card)
                            assigned = True
                            return card
                        if (
                            card.model_state in ("idle", "loaded_hot")
                            and card.reserved_by is None
                            and self._clock() >= card.next_try_at
                        ):
                            hot = card.model_state == "loaded_hot"
                            card.model_state = "loading"
                            card.reserved_by = token
                            card.last_error = None
                            card.activation_task = asyncio.create_task(
                                self._activate_card(card, hot=hot, preset_lease=card.lease),
                                name=f"mineru-ctrl-load-{card.spec.gpu}",
                            )
                            my_loading = card
                if time.monotonic() >= deadline:
                    raise ServiceError("work_wait_timeout", 504)
                await asyncio.sleep(0.1)
        except BaseException:
            if not assigned and my_loading is not None and my_loading.reserved_by is token:
                async with self._lock:
                    if my_loading.reserved_by is token:
                        my_loading.reserved_by = None
            if not assigned:
                await _release_if_unused()
            raise
        finally:
            if not assigned and my_loading is not None and my_loading.reserved_by is token:
                my_loading.reserved_by = None
            self._waiter_since.pop(wait_seq, None)
            self.waiting = max(0, self.waiting - 1)
            async with self._lock:
                card.pending_adopts = max(0, card.pending_adopts - 1)

    async def release_placement_ref(self, gpu: int) -> None:
        async with self._lock:
            card = self.cards.get(gpu)
            if not card:
                return
            card.placement_refs = max(0, card.placement_refs - 1)
            if card.placement_refs == 0 and card.busy == 0:
                self._touch_active(card)

    # ── 状态输出 ────────────────────────────────────────────────
    def health(self) -> dict[str, Any]:
        cards = [card.snapshot() for card in self.cards.values()]
        running_total = sum(int(c["running_tasks"]) for c in cards)
        queued_total = sum(int(c["queued_tasks"]) for c in cards)
        state = "idle"
        if any(c["model_state"] == "loading" for c in cards):
            state = "loading"
        elif running_total > 0:
            state = "serving"
        elif any(c["model_state"] in ("ready", "loaded_hot") for c in cards):
            state = "ready"
        inflight_total = sum(int(c["inflight"]) for c in cards)
        # 已转发但引擎任务状态尚未被轮询到的在途请求不能漏报（避免误判 idle）
        unrepresented_inflight = max(0, inflight_total - running_total - queued_total)
        serving = running_total + unrepresented_inflight
        if state != "loading" and serving > 0:
            state = "serving"
        waiting = len(self._waiter_since) + queued_total
        now = self._clock()
        wait_since = list(self._waiter_since.values())
        for card in self.cards.values():
            for tid, status in card.tasks.items():
                if status in ("pending", "queued"):
                    wait_since.append(card.task_since.get(tid, now))
        oldest = max(0.0, now - min(wait_since)) if wait_since else 0.0
        return {
            "ok": True,
            "controller": "mineru-multicard",
            "domain": "OCR",
            "version": "0.1.0",
            "state": state,
            "serving": serving,
            "waiting": waiting,
            "inflight_total": inflight_total,
            "oldest_wait_s": round(oldest, 3),
            "server_id": self.config.server_id,
            "allowed_gpus": list(self.config.allowed_gpus),
            "config_revision": self.config.revision,
            "config_error": self.config.last_error,
            "center_placement": bool(self.settings.center_placement),
            "scoped_unload": True,
            "heartbeat_error": self._heartbeat_error,
            "cards": cards,
        }
