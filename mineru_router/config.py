"""路由器配置：servers.json 与环境变量。"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit


@dataclass(frozen=True)
class ServerSpec:
    id: str
    name: str
    url: str
    maintenance_token: str = ""


@dataclass(frozen=True)
class Settings:
    listen_host: str = "127.0.0.1"
    listen_port: int = 7880
    servers_file: str = "/etc/mineru-router/servers.json"
    maintenance_token: str = ""
    forward_timeout_s: float = 3600.0
    short_timeout_s: float = 10.0
    poll_interval_s: float = 1.0
    max_body_bytes: int = 0  # 0 = 不限制请求体大小（大文件上传）
    min_free_bytes: int = 1024 ** 3  # 暂存磁盘保留余量，默认 1GiB
    spool_dir: str = ""  # 请求体落盘目录，留空用系统临时目录
    body_timeout_s: float = 300.0  # 请求体分块读取空闲超时（秒）
    body_total_timeout_s: float = 3600.0  # 请求体读取总时限（防 slowloris）
    header_timeout_s: float = 30.0  # 请求行/头部读取超时
    max_concurrent: int = 128  # 并发请求线程上限

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            listen_host=os.getenv("MINERU_ROUTER_LISTEN_HOST", "127.0.0.1"),
            listen_port=int(os.getenv("MINERU_ROUTER_LISTEN_PORT", "7880")),
            servers_file=os.getenv("MINERU_ROUTER_SERVERS_FILE", "/etc/mineru-router/servers.json"),
            maintenance_token=os.getenv("MINERU_ROUTER_MAINTENANCE_TOKEN", "").strip(),
            forward_timeout_s=float(os.getenv("MINERU_ROUTER_FORWARD_TIMEOUT_S", "3600")),
            short_timeout_s=float(os.getenv("MINERU_ROUTER_SHORT_TIMEOUT_S", "10")),
            poll_interval_s=float(os.getenv("MINERU_ROUTER_POLL_INTERVAL_S", "1.0")),
            max_body_bytes=max(0, int(os.getenv("MINERU_ROUTER_MAX_BODY_BYTES", "0"))),
            min_free_bytes=max(0, int(os.getenv("MINERU_ROUTER_MIN_FREE_BYTES", str(1024 ** 3)))),
            spool_dir=os.getenv("MINERU_ROUTER_SPOOL_DIR", "").strip(),
            body_timeout_s=max(1.0, float(os.getenv("MINERU_ROUTER_BODY_TIMEOUT_S", "300"))),
            body_total_timeout_s=max(1.0, float(os.getenv("MINERU_ROUTER_BODY_TOTAL_TIMEOUT_S", "3600"))),
            header_timeout_s=max(1.0, float(os.getenv("MINERU_ROUTER_HEADER_TIMEOUT_S", "30"))),
            max_concurrent=max(1, int(os.getenv("MINERU_ROUTER_MAX_CONCURRENT", "128"))),
        )


def _validate_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"服务器 url 非法: {url}")
    if parts.username or parts.password or parts.query or parts.fragment or parts.path not in ("", "/"):
        raise ValueError(f"服务器 url 不能包含凭据/路径/查询: {url}")
    return url.rstrip("/")


def load_servers(path: str | Path) -> list[ServerSpec]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    items = raw.get("servers") if isinstance(raw, dict) else raw
    if not isinstance(items, list) or not items:
        raise ValueError("servers.json 至少需要一个服务器")
    servers: list[ServerSpec] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("server 条目必须是对象")
        sid = str(item.get("id") or "").strip()
        if not sid or sid in seen:
            raise ValueError("server id 缺失或重复")
        seen.add(sid)
        name = str(item.get("name") or sid)
        url = _validate_url(str(item.get("url") or ""))
        token = str(item.get("maintenance_token") or "")
        servers.append(ServerSpec(id=sid, name=name, url=url, maintenance_token=token))
    return servers
