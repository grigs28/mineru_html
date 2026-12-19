"""50 上的 MinerU 多服务器路由：08 WebUI 调中心入口，分发到 71/70。"""
from __future__ import annotations

import http.client
import json
import os
import logging
import secrets
import shutil
import socket
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, urlsplit

from . import __version__
from .config import ServerSpec, Settings
from .state import (
    RouterState,
    aggregate_retention,
    extract_task_id,
    merge_file_lists,
    merge_task_lists,
    parse_task_ids,
    task_id_from_output_path,
)

log = logging.getLogger("mineru.router")

WORK_PATHS = {"/api/upload_with_progress", "/file_parse"}
BROADCAST_PATHS = {
    "/api/file_list",
    "/api/remove_file",
    "/api/clear_all",
    "/api/delete_output_files",
    "/api/queue/start",
    "/api/queue/stop",
    "/api/start_background_processing",
}
TOKEN_PATHS = {"/api/retention", "/api/maintenance/cleanup"}
HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length",
    "accept-encoding", "x-maintenance-token",
    "authorization", "x-api-key", "x-aster-api-key", "apikey", "cookie",
}
POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="mineru-router")


class _SpooledBody:
    """请求体落盘暂存（>内存阈值自动转临时文件），避免大文件占满内存。"""

    def __init__(self, file_obj, length: int):
        self.file = file_obj
        self.length = length

    def rewind(self) -> None:
        self.file.seek(0)

    def close(self) -> None:
        try:
            self.file.close()
        except Exception:
            pass


class _BodyError(Exception):
    def __init__(self, status: int, error: str):
        super().__init__(error)
        self.status = status
        self.error = error


def _spool_disk_free(spool_dir: str | None) -> int:
    try:
        return int(shutil.disk_usage(spool_dir or tempfile.gettempdir()).free)
    except Exception:
        return -1


class _DiskReserver:
    """并发请求共享的暂存磁盘额度预留，避免 TOCTOU 把磁盘写满。"""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._lock = threading.Lock()
        self.reserved = 0

    def reserve(self, n: int) -> bool:
        min_free = int(self.settings.min_free_bytes or 0)
        if min_free <= 0:
            return True
        with self._lock:
            free = _spool_disk_free(self.settings.spool_dir or None)
            if free < 0:
                return False
            if free - min_free - self.reserved < n:
                return False
            self.reserved += n
            return True

    def release(self, n: int) -> None:
        if n <= 0:
            return
        with self._lock:
            self.reserved = max(0, self.reserved - n)


def request_upstream(
    spec: ServerSpec,
    method: str,
    path: str,
    headers: dict[str, str],
    body,
    timeout: float,
) -> tuple[int, list[tuple[str, str]], bytes]:
    parts = urlsplit(spec.url)
    host = parts.hostname or ""
    port = parts.port or (443 if parts.scheme == "https" else 80)
    cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    conn = cls(host, port, timeout=timeout)
    try:
        if isinstance(body, _SpooledBody):
            body.rewind()
            req_headers = dict(headers)
            req_headers["Content-Length"] = str(body.length)
            if body.length:
                conn.request(method, path, body=body.file, headers=req_headers, encode_chunked=False)
            else:
                conn.request(method, path, body=b"", headers=req_headers)
        else:
            conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, resp.getheaders(), data
    finally:
        try:
            conn.close()
        except Exception:
            pass


class RouterServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, settings: Settings, state: RouterState):
        super().__init__(addr, RouterHandler)
        self.settings = settings
        self.state = state
        self.disk_reserver = _DiskReserver(settings)
        self._slots = threading.BoundedSemaphore(max(1, int(settings.max_concurrent)))

    def process_request(self, request, client_address):
        # 并发上限：满时立即拒绝并关闭连接，不阻塞 accept 也不无限创建线程
        if not self._slots.acquire(blocking=False):
            try:
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Connection: close\r\n"
                    b"Content-Length: 0\r\n\r\n"
                )
            except Exception:
                pass
            try:
                request.close()
            except Exception:
                pass
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class RouterHandler(BaseHTTPRequestHandler):
    server: RouterServer
    protocol_version = "HTTP/1.0"

    def setup(self):
        super().setup()
        self._watchdog_timer = None
        self._watchdog_event = None
        try:
            self.connection.settimeout(float(self.server.settings.header_timeout_s))
        except Exception:
            pass

    def _arm_watchdog(self, seconds: float):
        """绝对截止时间看门狗：到点 shutdown 连接，强制打断阻塞中的 read/readline。"""
        self._cancel_watchdog()
        hit = threading.Event()
        self._watchdog_event = hit

        def _fire():
            hit.set()
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass

        timer = threading.Timer(max(0.1, float(seconds)), _fire)
        timer.daemon = True
        timer.start()
        self._watchdog_timer = timer
        return hit

    def _cancel_watchdog(self):
        timer = getattr(self, "_watchdog_timer", None)
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass
        self._watchdog_timer = None

    def parse_request(self):
        hit = self._arm_watchdog(float(self.server.settings.header_timeout_s))
        try:
            ok = super().parse_request()
        except Exception:
            self.close_connection = True
            return False
        finally:
            self._cancel_watchdog()
        if hit.is_set():
            self.close_connection = True
            return False
        return ok

    def log_message(self, fmt, *args):
        log.info("%s - " + fmt, self.address_string(), *args)

    # ── 基础响应 ────────────────────────────────────────────────
    def _send_json(self, status: int, payload: object) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_upstream(self, status: int, headers, data: bytes) -> None:
        self.send_response(status)
        for key, value in headers:
            if key.lower() in ("connection", "keep-alive", "transfer-encoding", "content-length", "content-encoding"):
                continue
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def finish(self):
        try:
            super().finish()
        finally:
            self._close_spool()

    def _close_spool(self):
        spool = getattr(self, "_spool", None)
        if spool is not None:
            try:
                spool.close()
            except Exception:
                pass
            self._spool = None
        reserved = int(getattr(self, "_spool_reserved", 0) or 0)
        if reserved:
            try:
                self.server.disk_reserver.release(reserved)
            except Exception:
                pass
        self._spool_reserved = 0

    def _new_spool(self):
        max_mem = 8 * 1024 * 1024
        spool_dir = self.server.settings.spool_dir or None
        if spool_dir and not os.path.isdir(spool_dir):
            try:
                os.makedirs(spool_dir, exist_ok=True)
            except Exception:
                raise _BodyError(507, "insufficient_storage")
        try:
            spool = tempfile.SpooledTemporaryFile(max_size=max_mem, mode="w+b", dir=spool_dir)
        except Exception:
            raise _BodyError(507, "insufficient_storage")
        self._spool = spool
        return spool

    def _write_spool_chunk(self, spool, chunk: bytes, total: int, last_check: int) -> tuple[int, int]:
        # 先全局预留额度再写入，避免多并发请求 TOCTOU 超卖磁盘
        if not self.server.disk_reserver.reserve(len(chunk)):
            raise _BodyError(507, "insufficient_storage")
        self._spool_reserved = int(getattr(self, "_spool_reserved", 0) or 0) + len(chunk)
        try:
            spool.write(chunk)
        except OSError:
            raise _BodyError(507, "insufficient_storage")
        return total + len(chunk), last_check

    def _read_body(self):
        """读取请求体到内存/临时文件（大文件自动落盘）；不设大小上限，受总时限看门狗/空闲超时/共享磁盘额度保护。"""
        self._close_spool()
        self._spool_reserved = 0
        settings = self.server.settings
        max_body = int(settings.max_body_bytes or 0)
        idle_timeout = float(settings.body_timeout_s)
        deadline = time.monotonic() + float(settings.body_total_timeout_s)
        hit = self._arm_watchdog(float(settings.body_total_timeout_s))

        def _apply_timeout():
            remaining_total = deadline - time.monotonic()
            if remaining_total <= 0 or hit.is_set():
                raise _BodyError(408, "request_body_timeout")
            try:
                self.connection.settimeout(max(0.1, min(idle_timeout, remaining_total)))
            except Exception:
                pass

        def _read_exact(n: int) -> bytes:
            buf = bytearray()
            while len(buf) < n:
                _apply_timeout()
                # read1：每次只做一次底层 recv，不会因为对端缓慢滴流而越过绝对 deadline
                part = self.rfile.read1(min(n - len(buf), 1024 * 1024))
                if not part:
                    raise _BodyError(400, "invalid_request_body")
                buf.extend(part)
            return bytes(buf)

        te = (self.headers.get("Transfer-Encoding") or "").lower()
        try:
            _apply_timeout()
            if "chunked" in te:
                spool = self._new_spool()
                total = last_check = 0
                while True:
                    _apply_timeout()
                    line = self.rfile.readline(64)
                    if not line:
                        raise _BodyError(400, "invalid_request_body")
                    try:
                        size = int(line.split(b";", 1)[0].strip(), 16)
                    except ValueError:
                        raise _BodyError(400, "invalid_request_body")
                    if size == 0:
                        while True:
                            _apply_timeout()
                            trailer = self.rfile.readline(4096)
                            if trailer in (b"\r\n", b"\n", b""):
                                break
                        break
                    if max_body > 0 and total + size > max_body:
                        raise _BodyError(413, "request_body_too_large")
                    remaining = size
                    while remaining > 0:
                        chunk = _read_exact(min(1024 * 1024, remaining))
                        total, last_check = self._write_spool_chunk(spool, chunk, total, last_check)
                        remaining -= len(chunk)
                    _apply_timeout()
                    if self.rfile.read(2) != b"\r\n":
                        raise _BodyError(400, "invalid_request_body")
                spool.seek(0)
                return _SpooledBody(spool, total)
            raw_len = self.headers.get("Content-Length")
            try:
                length = int(raw_len or 0)
            except ValueError:
                raise _BodyError(400, "invalid_request_body")
            if length < 0:
                raise _BodyError(400, "invalid_request_body")
            if max_body > 0 and length > max_body:
                raise _BodyError(413, "request_body_too_large")
            if length == 0:
                return b""
            spool = self._new_spool()
            remaining = length
            total = last_check = 0
            while remaining > 0:
                chunk = _read_exact(min(1024 * 1024, remaining))
                total, last_check = self._write_spool_chunk(spool, chunk, total, last_check)
                remaining -= len(chunk)
            spool.seek(0)
            return _SpooledBody(spool, length)
        except (TimeoutError, OSError) as exc:
            self._close_spool()
            if hit.is_set() or isinstance(exc, TimeoutError) or "timed out" in str(exc).lower():
                raise _BodyError(408, "request_body_timeout")
            raise _BodyError(400, "invalid_request_body")
        except _BodyError:
            self._close_spool()
            raise
        finally:
            self._cancel_watchdog()

    def _headers_for(self, spec: ServerSpec | None = None, *, maintenance: bool = False) -> dict[str, str]:
        out: dict[str, str] = {}
        for key, value in self.headers.items():
            if key.lower() in HOP_HEADERS:
                continue
            out[key] = value
        out["Accept-Encoding"] = "identity"
        if maintenance and spec is not None and spec.maintenance_token:
            out["X-Maintenance-Token"] = spec.maintenance_token
        return out

    def _forward(
        self,
        spec: ServerSpec,
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes,
        timeout: float,
    ) -> tuple[int, list[tuple[str, str]], bytes] | None:
        try:
            result = request_upstream(spec, method, path, headers, body, timeout)
            self.server.state.mark_reachable(spec.id, True)
            return result
        except Exception as exc:  # noqa: BLE001
            log.warning("forward to %s failed: %s", spec.id, type(exc).__name__)
            self.server.state.mark_reachable(spec.id, False)
            return None

    def _fetch_all(self, path: str, timeout: float) -> list[tuple[ServerSpec, int, bytes]]:
        state = self.server.state

        def one(spec: ServerSpec):
            try:
                status, _headers, data = request_upstream(
                    spec, "GET", path, {"Accept-Encoding": "identity"}, b"", timeout
                )
                state.mark_reachable(spec.id, True)
                return spec, status, data
            except Exception:
                state.mark_reachable(spec.id, False)
                return spec, 0, b""

        futures = [POOL.submit(one, spec) for spec in state.servers]
        return [f.result() for f in futures]

    def _aggregate_tasks(self, timeout: float) -> tuple[int, bytes]:
        state = self.server.state
        results = self._fetch_all("/api/tasks", timeout)
        lists = []
        ok = 0
        for spec, status, data in results:
            if status != 200:
                continue
            try:
                items = json.loads(data.decode("utf-8"))
            except Exception:
                continue
            if not isinstance(items, list):
                continue
            ok += 1
            state.ingest_tasks(spec.id, items)
            lists.append(items)
        if ok == 0:
            return 503, b'{"error":"upstream_unreachable"}'
        return 200, json.dumps(merge_task_lists(lists), ensure_ascii=False).encode("utf-8")

    def _aggregate_file_list(self, timeout: float) -> tuple[int, bytes]:
        results = self._fetch_all("/api/file_list", timeout)
        lists = []
        ok = 0
        for _spec, status, data in results:
            if status != 200:
                continue
            try:
                items = json.loads(data.decode("utf-8"))
            except Exception:
                continue
            if not isinstance(items, list):
                continue
            ok += 1
            lists.append(items)
        if ok == 0:
            return 503, b'{"error":"upstream_unreachable"}'
        return 200, json.dumps(merge_file_lists(lists), ensure_ascii=False).encode("utf-8")

    def _broadcast(self, method: str, path: str, body: bytes, *, maintenance: bool = False) -> tuple[int, list, bytes]:
        state = self.server.state
        results: list[tuple[int, list, bytes]] = []
        for spec in state.servers:
            headers = self._headers_for(spec, maintenance=maintenance)
            res = self._forward(spec, method, path, headers, body, self.server.settings.forward_timeout_s)
            if res is not None:
                results.append(res)
        if not results:
            return 502, [], b'{"error":"upstream_unreachable"}'
        for status, headers, data in results:
            if status < 400:
                return status, headers, data
        return results[-1]

    def _resolve_task_server(self, task_id: str) -> ServerSpec | None:
        state = self.server.state
        spec = state.task_server(task_id)
        if spec is not None:
            return spec
        for candidate in state.servers:
            res = self._forward(
                candidate, "GET", f"/api/task/{quote(task_id, safe='')}",
                {"Accept-Encoding": "identity"}, b"", self.server.settings.short_timeout_s,
            )
            if res is not None and res[0] == 200:
                state.map_task(task_id, candidate.id)
                return candidate
        return None

    def _retention_get(self) -> None:
        state = self.server.state
        results = []
        parsed = []
        for spec in state.servers:
            headers = self._headers_for(spec, maintenance=True)
            res = self._forward(spec, "GET", "/api/retention", headers, b"", self.server.settings.short_timeout_s)
            if res is None:
                continue
            status, _h, data = res
            results.append((status, data))
            if status == 200:
                try:
                    item = json.loads(data.decode("utf-8"))
                except Exception:
                    continue
                if isinstance(item, dict):
                    parsed.append(item)
        merged = aggregate_retention(parsed)
        if merged is None:
            status, data = results[-1] if results else (502, b'{"error":"upstream_unreachable"}')
            self._send_upstream(status, [("Content-Type", "application/json")], data)
            return
        self._send_json(200, merged)

    # ── 主处理 ──────────────────────────────────────────────────
    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def do_PUT(self):
        self._handle()

    def do_DELETE(self):
        self._handle()

    def do_HEAD(self):
        self._handle()

    def _handle(self):
        settings = self.server.settings
        state = self.server.state
        method = self.command
        raw_path = self.path
        parts = urlsplit(raw_path)
        path = parts.path or "/"
        query = parts.query

        # 健康与状态
        if path == "/health" and method in ("GET", "HEAD"):
            snap = state.snapshot()
            self._send_json(200, {
                "ok": True, "router": "mineru-router", "version": __version__,
                **snap,
            })
            return

        # 维护接口：先校验本路由令牌（在读请求体之前），再用各服务器自己的维护令牌转发
        if path in TOKEN_PATHS:
            expected = settings.maintenance_token
            got = self.headers.get("X-Maintenance-Token") or ""
            if not expected or not got or not secrets.compare_digest(got, expected):
                self._send_json(401, {"detail": "unauthorized"})
                return

        try:
            body = self._read_body()
        except _BodyError as exc:
            self._send_json(exc.status, {"error": exc.error})
            return

        if path in TOKEN_PATHS:
            if path == "/api/retention" and method in ("GET", "HEAD"):
                self._retention_get()
                return
            status, headers, data = self._broadcast(method, raw_path, body, maintenance=True)
            self._send_upstream(status, headers, data)
            return

        # 触发模型工作的路径：选服务器 + 预留名额
        if path in WORK_PATHS:
            spec = state.pick_server()
            try:
                headers = self._headers_for()
                res = self._forward(spec, method, raw_path, headers, body, settings.forward_timeout_s)
                if res is None:
                    self._send_json(502, {"error": "upstream_unreachable"})
                    return
                status, resp_headers, data = res
                if path == "/api/upload_with_progress" and status == 200:
                    try:
                        payload = json.loads(data.decode("utf-8"))
                    except Exception:
                        payload = None
                    ids = parse_task_ids(payload)
                    if ids:
                        state.register_tasks(spec.id, ids)
                self._send_upstream(status, resp_headers, data)
            finally:
                state.release_reservation(spec.id)
            return

        # 聚合查询
        if path == "/api/tasks" and method in ("GET", "HEAD"):
            status, data = self._aggregate_tasks(settings.short_timeout_s)
            self._send_upstream(status, [("Content-Type", "application/json; charset=utf-8")], data)
            return
        if path == "/api/file_list" and method in ("GET", "HEAD"):
            status, data = self._aggregate_file_list(settings.short_timeout_s)
            self._send_upstream(status, [("Content-Type", "application/json; charset=utf-8")], data)
            return
        if path == "/api/queue/status" and method in ("GET", "HEAD"):
            results = self._fetch_all("/api/queue/status", settings.short_timeout_s)
            for _spec, status, data in results:
                if status == 200:
                    try:
                        item = json.loads(data.decode("utf-8"))
                    except Exception:
                        continue
                    if isinstance(item, dict) and item.get("queue_status") == "running":
                        self._send_json(200, {"queue_status": "running"})
                        return
            for _spec, status, data in results:
                if status != 0:
                    self._send_upstream(status, [("Content-Type", "application/json; charset=utf-8")], data)
                    return
            self._send_json(503, {"error": "upstream_unreachable"})
            return

        if path in BROADCAST_PATHS:
            status, headers, data = self._broadcast(method, raw_path, body)
            self._send_upstream(status, headers, data)
            return

        # 任务亲和路径
        task_id = extract_task_id(path, query)
        if not task_id:
            task_id = task_id_from_output_path(path, state.task_map)
        if task_id:
            spec = self._resolve_task_server(task_id)
            if spec is not None:
                res = self._forward(spec, method, raw_path, self._headers_for(), body, settings.forward_timeout_s)
                if res is None:
                    self._send_json(502, {"error": "upstream_unreachable"})
                    return
                self._send_upstream(*res)
                return
            if method in ("GET", "HEAD"):
                last = None
                for candidate in state.servers:
                    res = self._forward(candidate, method, raw_path, self._headers_for(), body, settings.forward_timeout_s)
                    if res is None:
                        continue
                    if res[0] != 404:
                        self._send_upstream(*res)
                        return
                    last = res
                if last is not None:
                    self._send_upstream(*last)
                    return
            self._send_json(404, {"error": "task_not_found"})
            return

        # 其他 GET：依次探测各服务器，返回第一个非 404
        if method in ("GET", "HEAD"):
            last = None
            for candidate in state.servers:
                res = self._forward(candidate, method, raw_path, self._headers_for(), body, settings.forward_timeout_s)
                if res is None:
                    continue
                if res[0] != 404:
                    self._send_upstream(*res)
                    return
                last = res
            if last is not None:
                self._send_upstream(*last)
                return
            self._send_json(502, {"error": "upstream_unreachable"})
            return

        # 其他写请求：默认发给第一台（71）
        spec = state.servers[0]
        res = self._forward(spec, method, raw_path, self._headers_for(), body, settings.forward_timeout_s)
        if res is None:
            self._send_json(502, {"error": "upstream_unreachable"})
            return
        self._send_upstream(*res)


def _poll_loop(settings: Settings, state: RouterState, stop: threading.Event) -> None:
    while not stop.is_set():
        for spec in state.servers:
            try:
                status, _headers, data = request_upstream(
                    spec, "GET", "/api/tasks", {"Accept-Encoding": "identity"}, b"", settings.short_timeout_s
                )
                state.mark_reachable(spec.id, True)
                if status == 200:
                    tasks = json.loads(data.decode("utf-8"))
                    if isinstance(tasks, list):
                        state.ingest_tasks(spec.id, tasks)
            except Exception:
                state.mark_reachable(spec.id, False)
        stop.wait(settings.poll_interval_s)


def serve(settings: Settings, state: RouterState) -> None:
    stop = threading.Event()
    poller = threading.Thread(target=_poll_loop, args=(settings, state, stop), name="mineru-router-poll", daemon=True)
    poller.start()
    httpd = RouterServer((settings.listen_host, settings.listen_port), settings, state)
    try:
        httpd.serve_forever()
    finally:
        stop.set()
        httpd.server_close()
