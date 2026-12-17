"""中心 ``/api/cluster/config`` 配置拉取与解析。

失败/非法配置保留 last-known-good；token 只进请求头，不进入错误文本。
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, replace
from pathlib import Path

import httpx

CONFIG_PATH = "/api/cluster/config"
MAX_CONFIG_BYTES = 256 * 1024


@dataclass(frozen=True)
class AllowedConfig:
    server_id: str = ""
    epoch: int | str = 0
    revision: int = 0
    allowed_gpus: tuple[int, ...] = ()
    last_error: str | None = None
    updated_at: float | None = None


def load_center_token(agent_env_file: str | Path, token_file: str | Path = "") -> str:
    if token_file:
        try:
            text = Path(token_file).read_text(encoding="utf-8").strip()
            if text:
                return text
        except OSError:
            pass
    try:
        for line in Path(agent_env_file).read_text(encoding="utf-8").splitlines():
            if line.startswith("IMAGEHUB_AGENT_TOKEN="):
                token = line.split("=", 1)[1].strip()
                if token:
                    return token
    except OSError:
        pass
    return ""


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _parse_epoch(raw, errors: list[str]) -> int | str:
    if _is_int(raw):
        if raw >= 0:
            return raw
        errors.append("缺少有效 epoch")
        return 0
    if isinstance(raw, str):
        if 1 <= len(raw) <= 128 and raw.strip() and not any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
            return raw
        errors.append("epoch 字符串非法")
        return 0
    errors.append("缺少有效 epoch")
    return 0


def _parse_gpu_list(raw, label: str, errors: list[str]) -> tuple[int, ...]:
    if not isinstance(raw, list):
        errors.append(f"{label} 必须是整数数组")
        return ()
    result: list[int] = []
    seen: set[int] = set()
    for item in raw:
        if not _is_int(item) or item < 0:
            errors.append(f"{label} 含非法 GPU 编号")
            return ()
        if item not in seen:
            seen.add(item)
            result.append(item)
    return tuple(result)


def parse_center_config(payload, known_gpus: set[int], domain: str = "OCR", engine: str = "mineru") -> AllowedConfig:
    """解析中心响应；任何字段非法都会写入 last_error，由调用方保留旧配置。"""
    errors: list[str] = []
    if not isinstance(payload, dict):
        return AllowedConfig(last_error="中心配置必须是 JSON 对象")

    server_id = payload.get("server_id")
    if not isinstance(server_id, str) or not server_id:
        errors.append("缺少有效 server_id")
        server_id = ""

    epoch = _parse_epoch(payload.get("epoch"), errors)

    revision = payload.get("revision")
    if not _is_int(revision) or revision < 0:
        errors.append("缺少有效 revision")
        revision = 0

    gpus: tuple[int, ...] = ()
    domains = payload.get("domains")
    dom_cfg = domains.get(domain) if isinstance(domains, dict) else None
    if not isinstance(dom_cfg, dict):
        errors.append(f"缺少 domains.{domain}")
    else:
        enabled = dom_cfg.get("enabled", True)
        if not isinstance(enabled, bool):
            errors.append(f"domains.{domain}.enabled 必须是布尔值")
        elif enabled is False:
            gpus = ()
        elif "models" in dom_cfg:
            models = dom_cfg.get("models")
            if not isinstance(models, dict):
                errors.append(f"domains.{domain}.models 必须是 JSON 对象")
            else:
                model = models.get(engine)
                if not isinstance(model, dict):
                    errors.append(f"models.{engine} 缺失或不是对象")
                else:
                    model_enabled = model.get("enabled", True)
                    if not isinstance(model_enabled, bool):
                        errors.append(f"models.{engine}.enabled 必须是布尔值")
                    elif model_enabled is False:
                        gpus = ()
                    elif "gpus" not in model:
                        errors.append(f"models.{engine} 缺少 gpus")
                    else:
                        gpus = _parse_gpu_list(model.get("gpus"), f"models.{engine}.gpus", errors)
        elif "gpus" in dom_cfg:
            gpus = _parse_gpu_list(dom_cfg.get("gpus"), f"domains.{domain}.gpus", errors)
        else:
            errors.append(f"domains.{domain} 缺少 models 或 gpus")

    # 只保留本机 cards.json 中存在的卡；其余忽略。
    allowed = tuple(sorted(g for g in gpus if g in known_gpus))
    return AllowedConfig(
        server_id=server_id,
        epoch=epoch,
        revision=revision,
        allowed_gpus=allowed,
        last_error="; ".join(errors) if errors else None,
    )


class CenterConfigClient:
    """异步中心配置客户端；失败保留 last-known-good。"""

    def __init__(
        self,
        center_url: str,
        token: str,
        ca_file: str | Path | None,
        known_gpus: set[int],
        initial_gpus: tuple[int, ...] = (),
        domain: str = "OCR",
        engine: str = "mineru",
        timeout: float = 3.0,
        transport: httpx.AsyncBaseTransport | None = None,
        clock=time.time,
    ) -> None:
        if not isinstance(center_url, str) or not center_url.startswith("https://"):
            raise ValueError("中心配置地址必须使用 HTTPS")
        self._base_url = center_url.rstrip("/")
        self._token = token or ""
        self._known = set(known_gpus)
        self._domain = domain
        self._engine = engine
        self._timeout = timeout
        self._clock = clock
        # 未成功拉到中心配置前默认不允许任何 GPU（fail-closed）
        self._last = AllowedConfig(allowed_gpus=tuple(sorted(g for g in initial_gpus if g in self._known)))
        kwargs: dict = {"follow_redirects": False, "timeout": timeout}
        if ca_file:
            kwargs["verify"] = str(ca_file)
        if transport is not None:
            kwargs["transport"] = transport
        self._http = httpx.AsyncClient(**kwargs)

    @property
    def last(self) -> AllowedConfig:
        return self._last

    async def aclose(self) -> None:
        await self._http.aclose()

    def _sanitize(self, text: str) -> str:
        return text.replace(self._token, "***") if self._token else text

    def _with_error(self, message: str) -> AllowedConfig:
        return replace(self._last, last_error=self._sanitize(message))

    async def _request(self) -> tuple[int, bytes]:
        headers = {"Accept-Encoding": "identity"}
        if self._token:
            headers["X-Agent-Token"] = self._token
        async with self._http.stream(
            "GET",
            f"{self._base_url}{CONFIG_PATH}",
            headers=headers,
            timeout=self._timeout,
            follow_redirects=False,
        ) as response:
            status = response.status_code
            if status != 200:
                return status, b""
            encoding = response.headers.get("content-encoding")
            if encoding is not None and encoding.strip().lower() != "identity":
                raise ValueError("中心配置响应使用了不支持的 Content-Encoding")
            if response.is_stream_consumed:
                content = response.content
                if len(content) > MAX_CONFIG_BYTES:
                    raise ValueError("中心配置响应超过 256 KiB 上限")
                return status, content
            content = bytearray()
            async for chunk in response.aiter_raw():
                if len(content) + len(chunk) > MAX_CONFIG_BYTES:
                    raise ValueError("中心配置响应超过 256 KiB 上限")
                content.extend(chunk)
            return status, bytes(content)

    async def fetch(self) -> AllowedConfig:
        try:
            async with asyncio.timeout(self._timeout):
                status, body = await self._request()
        except Exception as exc:  # noqa: BLE001
            message = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            return self._with_error(message)
        if status != 200:
            return self._with_error(f"中心配置请求失败: HTTP {status}")
        try:
            payload = json.loads(body.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            return self._with_error(f"中心配置响应不是有效 JSON: {type(exc).__name__}")
        parsed = parse_center_config(payload, self._known, self._domain, self._engine)
        if parsed.last_error:
            return self._with_error(parsed.last_error)
        updated = replace(parsed, last_error=None, updated_at=float(self._clock()))
        self._last = updated
        return updated
