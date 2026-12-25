"""多卡控制器配置：cards.json 与环境变量。"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit


@dataclass(frozen=True)
class WorkerSpec:
    """单张物理 GPU 上的一个 MinerU 模型实例（一容器/业务口/控制口）。"""
    gpu: int
    api_url: str
    control_url: str
    control_token: str
    container: str = ""
    host_output_dir: str = ""
    concurrency: int = 2


@dataclass(frozen=True)
class CardSpec:
    gpu: int
    api_url: str
    control_url: str
    control_token: str
    container: str = ""
    host_output_dir: str = ""  # 宿主机挂载的引擎 /app/output 目录（停容器后只读服务用）
    workers: tuple[WorkerSpec, ...] = ()

    def worker_specs(self) -> tuple[WorkerSpec, ...]:
        """本卡的所有模型实例；旧配置自动退化为单实例。"""
        if self.workers:
            return self.workers
        return (WorkerSpec(
            gpu=self.gpu, api_url=self.api_url, control_url=self.control_url,
            control_token=self.control_token, container=self.container,
            host_output_dir=self.host_output_dir, concurrency=1,
        ),)

    def capacity(self, legacy_workers: int) -> int:
        """对外声明的每卡并发容量：多实例配置按实例并发求和；旧配置沿用 workers。"""
        if not self.workers:
            return max(1, int(legacy_workers))
        return max(1, sum(max(1, int(w.concurrency)) for w in self.workers))


@dataclass(frozen=True)
class Settings:
    listen_host: str = "0.0.0.0"
    listen_port: int = 5555
    cards_file: str = "/etc/mineru/cards.json"
    center_url: str = "https://192.168.0.50:8443"
    agent_env_file: str = "/etc/imagehub/agent.env"
    center_token_file: str = ""
    center_ca: str = "/etc/imagehub/agent-ca.crt"
    domain: str = "OCR"
    engine: str = "mineru"
    config_ttl_s: float = 60.0
    idle_grace_s: float = 15.0
    auto_unload: bool = True
    auto_release_lease: bool = False
    lease_release_grace_s: float = 0.0
    cleanup_enabled: bool = True
    cleanup_url: str = "https://127.0.0.1:5569/api/internal/image/release"
    cleanup_ca: str = "/etc/imagehub/tls/imagehub.crt"
    cleanup_threshold_mb: int = 1024
    cleanup_wait_s: float = 30.0
    cleanup_force: bool = True
    unload_force_fallback: bool = True
    full_vram_release: bool = True
    full_release_timeout_s: float = 120.0
    center_placement: bool = False
    workers: int = 2
    mem_budget_mb: int = 0
    heartbeat_interval_s: float = 5.0
    max_queue_per_card: int = 100
    body_idle_timeout_s: float = 60.0
    body_total_timeout_s: float = 600.0
    read_hold_max_s: float = 300.0
    read_touch_max_s: float = 120.0
    lease_ttl_s: int = 900
    lease_renew_ratio: float = 0.4
    work_wait_s: float = 600.0
    per_card_capacity: int = 2
    load_timeout_s: float = 300.0
    unload_timeout_s: float = 90.0
    shutdown_timeout_s: float = 20.0
    forward_timeout_s: float = 3600.0
    task_poll_s: float = 1.0
    retry_backoff_s: float = 2.0
    state_file: str = ""
    max_task_records: int = 10000
    ingest_url: str = ""
    ingest_token: str = ""
    ingest_timeout_s: float = 3600.0
    ingest_retry_max_s: float = 300.0
    status_token: str = ""

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            listen_host=os.getenv("MINERU_CTRL_LISTEN_HOST", "0.0.0.0"),
            listen_port=int(os.getenv("MINERU_CTRL_LISTEN_PORT", "5555")),
            cards_file=os.getenv("MINERU_CTRL_CARDS_FILE", "/etc/mineru/cards.json"),
            center_url=os.getenv("MINERU_CTRL_CENTER_URL", "https://192.168.0.50:8443").rstrip("/"),
            agent_env_file=os.getenv("MINERU_CTRL_AGENT_ENV", "/etc/imagehub/agent.env"),
            center_token_file=os.getenv("MINERU_CTRL_CENTER_TOKEN_FILE", ""),
            center_ca=os.getenv("MINERU_CTRL_CENTER_CA", "/etc/imagehub/agent-ca.crt"),
            domain=os.getenv("MINERU_CTRL_DOMAIN", "OCR").upper(),
            engine=os.getenv("MINERU_CTRL_ENGINE", "mineru"),
            config_ttl_s=float(os.getenv("MINERU_CTRL_CONFIG_TTL_S", "60")),
            idle_grace_s=float(os.getenv("MINERU_CTRL_IDLE_GRACE_S", "15")),
            auto_unload=os.getenv("MINERU_CTRL_AUTO_UNLOAD", "1").strip().lower() in ("1", "true", "yes", "on"),
            auto_release_lease=os.getenv("MINERU_CTRL_AUTO_RELEASE_LEASE", "0").strip().lower() in ("1", "true", "yes", "on"),
            lease_release_grace_s=float(os.getenv("MINERU_CTRL_LEASE_RELEASE_GRACE_S", "0")),
            cleanup_enabled=os.getenv("MINERU_CTRL_CLEANUP_ENABLED", "1").strip().lower() in ("1", "true", "yes", "on"),
            cleanup_url=os.getenv("MINERU_CTRL_CLEANUP_URL", "https://127.0.0.1:5569/api/internal/image/release"),
            cleanup_ca=os.getenv("MINERU_CTRL_CLEANUP_CA", "/etc/imagehub/tls/imagehub.crt"),
            cleanup_threshold_mb=int(os.getenv("MINERU_CTRL_CLEANUP_THRESHOLD_MB", "1024")),
            cleanup_wait_s=float(os.getenv("MINERU_CTRL_CLEANUP_WAIT_S", "30")),
            cleanup_force=os.getenv("MINERU_CTRL_CLEANUP_FORCE", "1").strip().lower() in ("1", "true", "yes", "on"),
            unload_force_fallback=os.getenv("MINERU_CTRL_UNLOAD_FORCE_FALLBACK", "1").strip().lower() in ("1", "true", "yes", "on"),
            full_vram_release=os.getenv("MINERU_CTRL_FULL_VRAM_RELEASE", "1").strip().lower() in ("1", "true", "yes", "on"),
            full_release_timeout_s=float(os.getenv("MINERU_CTRL_FULL_RELEASE_TIMEOUT_S", "120")),
            center_placement=os.getenv("MINERU_CTRL_CENTER_PLACEMENT", "0").strip().lower() in ("1", "true", "yes", "on"),
            workers=max(1, int(os.getenv("MINERU_CTRL_WORKERS", "2"))),
            mem_budget_mb=max(0, int(os.getenv("MINERU_CTRL_MEM_BUDGET_MB", "0"))),
            heartbeat_interval_s=max(1.0, float(os.getenv("MINERU_CTRL_HEARTBEAT_INTERVAL_S", "5"))),
            max_queue_per_card=max(1, int(os.getenv("MINERU_CTRL_MAX_QUEUE_PER_CARD", "100"))),
            body_idle_timeout_s=max(1.0, float(os.getenv("MINERU_CTRL_BODY_IDLE_TIMEOUT_S", "60"))),
            body_total_timeout_s=max(60.0, float(os.getenv("MINERU_CTRL_BODY_TOTAL_TIMEOUT_S", "600"))),
            read_hold_max_s=max(1.0, float(os.getenv("MINERU_CTRL_READ_HOLD_MAX_S", "300"))),
            read_touch_max_s=max(0.0, float(os.getenv("MINERU_CTRL_READ_TOUCH_MAX_S", "120"))),
            lease_ttl_s=int(os.getenv("MINERU_CTRL_LEASE_TTL_S", "900")),
            lease_renew_ratio=float(os.getenv("MINERU_CTRL_LEASE_RENEW_RATIO", "0.4")),
            work_wait_s=float(os.getenv("MINERU_CTRL_WORK_WAIT_S", "600")),
            per_card_capacity=max(1, int(os.getenv("MINERU_CTRL_PER_CARD_CAPACITY", "2"))),
            load_timeout_s=float(os.getenv("MINERU_CTRL_LOAD_TIMEOUT_S", "300")),
            unload_timeout_s=float(os.getenv("MINERU_CTRL_UNLOAD_TIMEOUT_S", "90")),
            shutdown_timeout_s=float(os.getenv("MINERU_CTRL_SHUTDOWN_TIMEOUT_S", "20")),
            forward_timeout_s=float(os.getenv("MINERU_CTRL_FORWARD_TIMEOUT_S", "3600")),
            task_poll_s=float(os.getenv("MINERU_CTRL_TASK_POLL_S", "1.0")),
            retry_backoff_s=float(os.getenv("MINERU_CTRL_RETRY_BACKOFF_S", "2.0")),
            state_file=os.getenv("MINERU_CTRL_STATE_FILE", "/var/lib/mineru-controller/state.json").strip(),
            max_task_records=max(100, int(os.getenv("MINERU_CTRL_MAX_TASK_RECORDS", "10000"))),
            ingest_url=os.getenv("MINERU_CTRL_INGEST_URL", "").strip(),
            ingest_token=os.getenv("MINERU_CTRL_INGEST_TOKEN", "").strip(),
            ingest_timeout_s=max(10.0, float(os.getenv("MINERU_CTRL_INGEST_TIMEOUT_S", "3600"))),
            ingest_retry_max_s=max(5.0, float(os.getenv("MINERU_CTRL_INGEST_RETRY_MAX_S", "300"))),
            status_token=os.getenv("MINERU_CTRL_TOKEN", "").strip(),
        )


def _loopback_http_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    return parts.scheme == "http" and host in ("127.0.0.1", "localhost", "::1") and bool(parts.port)


def _validate_worker_urls(label: str, api_url: str, control_url: str, token: str) -> None:
    if not _loopback_http_url(api_url):
        raise ValueError(f"{label}.api_url 必须是回环 http 地址")
    if not _loopback_http_url(control_url):
        raise ValueError(f"{label}.control_url 必须是回环 http 地址")
    if not token:
        raise ValueError(f"{label}.control_token 不能为空")


def _validate_container_name(label: str, container: str) -> None:
    if container and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}", container):
        raise ValueError(f"{label}.container 非法")


def _validate_host_output_dir(label: str, host_output_dir: str) -> None:
    if host_output_dir and not host_output_dir.startswith("/"):
        raise ValueError(f"{label}.host_output_dir 必须是绝对路径")


def load_cards(path: str | Path) -> dict[int, CardSpec]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("cards"), dict):
        raise ValueError("cards.json 必须包含 cards 对象")
    cards: dict[int, CardSpec] = {}
    for key, value in raw["cards"].items():
        if not isinstance(value, dict):
            raise ValueError(f"cards[{key}] 必须是对象")
        gpu = value.get("gpu", key)
        if isinstance(gpu, bool) or not isinstance(gpu, int) or gpu < 0:
            raise ValueError(f"cards[{key}].gpu 必须是非负整数")
        if gpu in cards:
            raise ValueError(f"重复的 GPU 配置: {gpu}")
        raw_workers = value.get("workers")
        if raw_workers is not None:
            if not isinstance(raw_workers, list) or not raw_workers:
                raise ValueError(f"cards[{key}].workers 必须是非空数组")
            workers: list[WorkerSpec] = []
            containers: set[str] = set()
            for idx, item in enumerate(raw_workers):
                label = f"cards[{key}].workers[{idx}]"
                if not isinstance(item, dict):
                    raise ValueError(f"{label} 必须是对象")
                api_url = str(item.get("api_url") or "").rstrip("/")
                control_url = str(item.get("control_url") or "").rstrip("/")
                token = str(item.get("control_token") or "")
                container = str(item.get("container") or "").strip()
                host_output_dir = str(item.get("host_output_dir") or "").strip().rstrip("/")
                _validate_worker_urls(label, api_url, control_url, token)
                _validate_container_name(label, container)
                _validate_host_output_dir(label, host_output_dir)
                if container:
                    if container in containers:
                        raise ValueError(f"{label}.container 重复: {container}")
                    containers.add(container)
                raw_conc = item.get("concurrency", 2)
                if isinstance(raw_conc, bool) or not isinstance(raw_conc, int) or raw_conc < 1 or raw_conc > 16:
                    raise ValueError(f"{label}.concurrency 必须在 1..16")
                workers.append(WorkerSpec(
                    gpu=gpu, api_url=api_url, control_url=control_url,
                    control_token=token, container=container,
                    host_output_dir=host_output_dir, concurrency=raw_conc,
                ))
            first = workers[0]
            cards[gpu] = CardSpec(
                gpu=gpu, api_url=first.api_url, control_url=first.control_url,
                control_token=first.control_token, container=first.container,
                host_output_dir=first.host_output_dir, workers=tuple(workers),
            )
            continue
        api_url = str(value.get("api_url") or "").rstrip("/")
        control_url = str(value.get("control_url") or "").rstrip("/")
        token = str(value.get("control_token") or "")
        container = str(value.get("container") or "").strip()
        host_output_dir = str(value.get("host_output_dir") or "").strip().rstrip("/")
        _validate_worker_urls(f"cards[{key}]", api_url, control_url, token)
        _validate_container_name(f"cards[{key}]", container)
        _validate_host_output_dir(f"cards[{key}]", host_output_dir)
        cards[gpu] = CardSpec(
            gpu=gpu, api_url=api_url, control_url=control_url,
            control_token=token, container=container,
            host_output_dir=host_output_dir,
        )
    if not cards:
        raise ValueError("cards.json 至少需要一张卡")
    return cards
