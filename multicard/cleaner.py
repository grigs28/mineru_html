"""租约后 GPU 清卡：先请 ImageHub 释放图像后端，清不掉再 stop/kill 占用进程。"""
from __future__ import annotations

import asyncio
import os
import re
import signal
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .config import Settings

DENY_SYSTEMD_UNITS = {
    "docker.service", "containerd.service", "ssh.service", "sshd.service",
    "mineru-controller.service", "mineru-router.service",
    "imagehub.service", "imagehub-agent.service",
    "paddleocr-controller.service", "paddleocr-gateway.service",
}
DENY_SYSTEMD_PREFIXES = ("docker", "containerd", "systemd-", "ssh", "mineru-", "imagehub")
DENY_CONTAINERS = {"mineru-web", "mineru-web-0", "mineru-web-1", "mineru-controller", "mineru-router"}
DENY_CONTAINER_PREFIXES = ("mineru-web", "mineru-controller", "mineru-router", "imagehub")


@dataclass
class CleanResult:
    ok: bool
    action: str = "none"
    error: str | None = None
    other_mb_before: int = 0
    other_mb_after: int = 0
    killed: list[str] = field(default_factory=list)


class CardCleaner:
    def __init__(self, settings: Settings, own_containers: tuple[str, ...] | list[str] = ()) -> None:
        self.settings = settings
        self._own_containers = tuple(c for c in own_containers if c)
        self._token_cache: str | None = None

    async def _run(self, cmd: list[str], timeout: float = 10.0) -> str | None:
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            if proc.returncode != 0:
                return None
            return out.decode("utf-8", errors="replace")
        except Exception:
            return None

    async def _own_container_ids(self) -> set[str]:
        """只认本控制器管理的卡容器 ID（正向身份，不用命令行子串）。"""
        ids: set[str] = set()
        for name in self._own_containers:
            out = await self._run(["docker", "inspect", "--format", "{{.Id}}", name], timeout=10.0)
            if out:
                cid = out.strip()
                if len(cid) >= 12 and all(ch in "0123456789abcdef" for ch in cid.lower()):
                    ids.add(cid.lower())
        return ids

    @staticmethod
    def _proc_starttime(pid: int) -> str | None:
        try:
            text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        except OSError:
            return None
        try:
            fields = text.rsplit(")", 1)[1].split()
            return fields[19]  # starttime (field 22)
        except (IndexError, ValueError):
            return None

    def _pid_same(self, pid: int, starttime: str | None) -> bool:
        return bool(starttime) and self._proc_starttime(pid) == starttime

    def _is_own_pid(self, pid: int, own_ids: set[str]) -> bool:
        if pid == os.getpid():
            return True
        # 无法正向确认卡容器身份时不排除任何进程（fail-closed）
        if not own_ids:
            return False
        try:
            cgroup = Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8").lower()
        except OSError:
            return False
        return any(cid in cgroup for cid in own_ids)

    async def gpu_processes(self, gpu: int) -> list[dict] | None:
        """返回目标物理 GPU 上的计算进程 [{pid, used_mb, own, starttime}]；查询失败 None。"""
        gpus = await self._run(["nvidia-smi", "--query-gpu=index,uuid", "--format=csv,noheader"])
        if gpus is None:
            return None
        uuid = None
        for line in gpus.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 2 and parts[0] == str(gpu):
                uuid = parts[1]
                break
        if not uuid:
            return None
        apps = await self._run(["nvidia-smi", "--query-compute-apps=gpu_uuid,pid,used_memory", "--format=csv,noheader"])
        if apps is None:
            return None
        own_ids = await self._own_container_ids()
        result: list[dict] = []
        for line in apps.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 3 or parts[0] != uuid:
                continue
            try:
                pid = int(parts[1])
                used = int(float(parts[2].replace("MiB", "").strip()))
            except ValueError:
                continue
            starttime = self._proc_starttime(pid)
            result.append({
                "pid": pid, "used_mb": used,
                "own": self._is_own_pid(pid, own_ids),
                "starttime": starttime,
            })
        return result

    def _load_cleanup_token(self) -> str:
        if self._token_cache is not None:
            return self._token_cache
        token = ""
        try:
            for line in Path(self.settings.agent_env_file).read_text(encoding="utf-8").splitlines():
                if line.startswith("IMAGEHUB_NODE_TOKEN="):
                    token = line.split("=", 1)[1].strip()
                    break
        except OSError:
            token = ""
        self._token_cache = token
        return token

    async def _image_release(self, gpu: int | None = None) -> None:
        url = self.settings.cleanup_url
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise RuntimeError("cleanup_url_invalid")
        if parts.scheme == "http" and parts.hostname not in ("127.0.0.1", "localhost", "::1"):
            raise RuntimeError("cleanup_url_invalid")
        token = self._load_cleanup_token()
        if not token:
            raise RuntimeError("image_release_no_token")
        verify: object = True
        ca = self.settings.cleanup_ca
        if parts.scheme == "https" and ca:
            verify = ca if Path(ca).is_file() else True
        timeout = max(1.0, min(self.settings.cleanup_wait_s, 30.0))
        try:
            domain = str(getattr(self.settings, "domain", "") or "OCR").strip().upper() or "OCR"
            payload = {"gpus": [int(gpu)], "domain": domain} if gpu is not None else {}
            async with httpx.AsyncClient(verify=verify, follow_redirects=False, timeout=timeout, trust_env=False) as client:
                r = await client.post(url, json=payload, headers={"X-Node-Token": token})
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"image_release_{type(exc).__name__}") from exc
        if r.status_code == 409:
            raise RuntimeError("image_busy")
        if not (200 <= r.status_code < 300):
            raise RuntimeError(f"image_release_http_{r.status_code}")

    @staticmethod
    def _container_id(pid: int) -> str | None:
        try:
            text = Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8")
        except OSError:
            return None
        m = re.search(r"docker[-/]([0-9a-f]{12,64})(?:\.scope)?", text)
        return m.group(1) if m else None

    async def _container_name(self, pid: int) -> str | None:
        cid = self._container_id(pid)
        if not cid:
            return None
        out = await self._run(["docker", "inspect", "--format", "{{.Name}}", cid], timeout=10.0)
        if not out:
            return None
        name = out.strip().lstrip("/")
        if name and all(ch.isalnum() or ch in "_.-" for ch in name):
            return name
        return None

    def _signal_pid(self, pid: int, starttime: str | None, sig: int) -> bool:
        """用 pidfd（若可用）并在发信号前再次核对 starttime，防 PID 复用误杀。"""
        fd = None
        try:
            if hasattr(os, "pidfd_open"):
                try:
                    fd = os.pidfd_open(pid)
                except OSError:
                    return False
            if not self._pid_same(pid, starttime):
                return False
            if fd is not None and hasattr(signal, "pidfd_send_signal"):
                signal.pidfd_send_signal(fd, sig)
            else:
                os.kill(pid, sig)
            return True
        except (ProcessLookupError, PermissionError, OSError):
            return False
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass

    async def _force_reclaim(self, procs: list[dict]) -> list[str]:
        """清不掉时的升级顺序：先 stop（systemd/docker），仍占着才 kill。

        受保护的系统单元/容器直接跳过，绝不 fall through 到 kill。
        每个动作前都核对 /proc starttime，防止 PID 复用误伤新进程。
        """
        killed: list[str] = []
        for proc in procs:
            if proc.get("own"):
                continue
            pid = int(proc["pid"])
            starttime = proc.get("starttime")
            if not self._pid_same(pid, starttime):
                continue
            unit = self._systemd_unit(pid)
            if unit:
                if unit in DENY_SYSTEMD_UNITS or unit.startswith(DENY_SYSTEMD_PREFIXES):
                    continue
                if not self._pid_same(pid, starttime):
                    continue
                await self._run(["systemctl", "stop", unit], timeout=30.0)
                killed.append(f"unit:{unit}")
                await asyncio.sleep(0.5)
                if not Path(f"/proc/{pid}").exists():
                    continue
            else:
                container = await self._container_name(pid)
                if container:
                    if container in DENY_CONTAINERS or container.startswith(DENY_CONTAINER_PREFIXES):
                        continue
                    if not self._pid_same(pid, starttime):
                        continue
                    await self._run(["docker", "stop", "-t", "10", container], timeout=30.0)
                    killed.append(f"container:{container}")
                    await asyncio.sleep(0.5)
                    if not Path(f"/proc/{pid}").exists():
                        continue
            # 最后才 kill（TERM → KILL），每次先核对身份
            if self._signal_pid(pid, starttime, signal.SIGTERM):
                killed.append(f"pid:{pid}")
            for _ in range(10):
                if not self._pid_same(pid, starttime):
                    break
                await asyncio.sleep(0.2)
            if self._pid_same(pid, starttime):
                self._signal_pid(pid, starttime, signal.SIGKILL)
        return killed

    @staticmethod
    def _systemd_unit(pid: int) -> str | None:
        try:
            text = Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8")
        except OSError:
            return None
        for line in text.splitlines():
            marker = "/system.slice/"
            if marker in line:
                unit = line.split(marker, 1)[1].strip()
                if "/" in unit:
                    unit = unit.split("/", 1)[0]
                if unit.endswith((".service", ".scope")):
                    return unit
        return None

    async def _other_mb(self, gpu: int) -> int | None:
        procs = await self.gpu_processes(gpu)
        if procs is None:
            return None
        return sum(int(p["used_mb"]) for p in procs if not p.get("own"))

    async def _wait_other_free(self, gpu: int, threshold: int, deadline: float) -> int | None:
        while True:
            other = await self._other_mb(gpu)
            if other is None:
                return None
            if other <= threshold:
                return other
            if time.monotonic() >= deadline:
                return other
            await asyncio.sleep(0.5)

    async def clean(self, gpu: int) -> CleanResult:
        threshold = int(self.settings.cleanup_threshold_mb)
        procs = await self.gpu_processes(gpu)
        if procs is None:
            return CleanResult(False, "query_failed", "gpu_query_failed")
        other_before = sum(int(p["used_mb"]) for p in procs if not p.get("own"))
        if other_before <= threshold:
            return CleanResult(True, "none", None, other_before, other_before)

        errors: list[str] = []
        # 1) 先请 ImageHub 正常释放图像后端（不打断忙的图像任务）
        try:
            await self._image_release(gpu)
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc))
        api_deadline = time.monotonic() + min(self.settings.cleanup_wait_s, 15.0)
        other_after = await self._wait_other_free(gpu, threshold, api_deadline)
        if other_after is not None and other_after <= threshold:
            return CleanResult(True, "image_release", None, other_before, other_after)

        # 2) 清不掉：租约已归我方，强制 stop/kill 占用进程
        killed: list[str] = []
        if self.settings.cleanup_force:
            fresh = await self.gpu_processes(gpu)
            if fresh is not None:
                killed = await self._force_reclaim(fresh)
            force_deadline = time.monotonic() + self.settings.cleanup_wait_s
            other_after = await self._wait_other_free(gpu, threshold, force_deadline)
            if other_after is not None and other_after <= threshold:
                return CleanResult(True, "force", None, other_before, other_after, killed)
        result_other = other_after if other_after is not None else other_before
        err = "; ".join(errors) if errors else f"gpu_still_busy_{result_other}mb"
        return CleanResult(False, "failed", err, other_before, result_other, killed)
