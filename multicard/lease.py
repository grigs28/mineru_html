"""向 Aster 中心申请/续期/释放单卡租约（与 71 网关同一套接口）。"""
from __future__ import annotations

from dataclasses import dataclass

import httpx


class LeaseError(Exception):
    """租约请求失败或响应非法。"""


class LeaseTimeout(LeaseError):
    """等待 GPU 租约超时。"""


class LeaseLost(LeaseError):
    """租约已失效（404/409/身份不一致）。"""


class AdoptError(LeaseError):
    """中心 adopt 失败；中心明确状态时保留在 center_status。"""

    def __init__(self, center_status: int | None, reason: str = ""):
        super().__init__(reason or "adopt_failed")
        self.center_status = center_status
        self.reason = reason or "adopt_failed"


@dataclass
class Lease:
    gpu: int
    lease_id: str
    epoch: int
    expires_at: float
    ttl_s: int
    group_id: str
    immortal: bool = False  # 中心 expires_at=0 表示无过期


class LeaseClient:
    def __init__(
        self,
        center_url: str,
        token: str,
        ca_file: str | None,
        domain: str = "OCR",
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not isinstance(center_url, str) or not center_url.startswith("https://"):
            raise ValueError("中心地址必须使用 HTTPS")
        self._base = center_url.rstrip("/")
        self._token = token or ""
        self._domain = domain
        kwargs: dict = {"follow_redirects": False, "timeout": 35.0}
        if ca_file:
            kwargs["verify"] = str(ca_file)
        if transport is not None:
            kwargs["transport"] = transport
        self._http = httpx.AsyncClient(**kwargs)

    async def aclose(self) -> None:
        await self._http.aclose()

    def _headers(self) -> dict[str, str]:
        headers = {"Accept-Encoding": "identity"}
        if self._token:
            headers["X-Agent-Token"] = self._token
        return headers

    async def _post(self, path: str, body: dict, timeout: float | None = None) -> dict:
        try:
            r = await self._http.post(
                f"{self._base}{path}",
                json=body,
                headers=self._headers(),
                timeout=timeout if timeout is not None else self._http.timeout,
            )
        except httpx.TimeoutException as exc:
            raise LeaseTimeout("中心租约请求超时") from exc
        except Exception as exc:
            raise LeaseError(f"中心租约请求失败: {type(exc).__name__}") from exc
        if r.status_code == 504:
            raise LeaseTimeout("等待 GPU 租约超时")
        if r.status_code in (401, 403, 404, 409):
            raise LeaseLost(f"HTTP {r.status_code}")
        if r.status_code != 200:
            raise LeaseError(f"中心租约请求失败: HTTP {r.status_code}")
        try:
            data = r.json()
        except Exception as exc:
            raise LeaseError("中心租约响应不是 JSON") from exc
        if not isinstance(data, dict):
            raise LeaseError("中心租约响应格式非法")
        return data

    async def acquire(self, gpu: int, ttl_s: int, wait_s: float) -> Lease:
        group_id = f"mineru-gpu-{gpu}"
        body = {
            "domain": self._domain,
            "gpus": [gpu],
            "workers": 1,
            "ttl_s": int(ttl_s),
            "wait_s": int(max(0, wait_s)),
            "group_id": group_id,
        }
        data = await self._post(
            "/api/cluster/lease/acquire",
            body,
            timeout=max(30.0, float(wait_s) + 30.0),
        )
        lease_id = data.get("lease_id")
        epoch = data.get("epoch")
        gpus = data.get("gpus")
        if not isinstance(lease_id, str) or not lease_id or isinstance(epoch, bool) or not isinstance(epoch, int):
            raise LeaseError("中心租约响应缺少 lease_id/epoch")
        valid_gpus = (
            isinstance(gpus, list) and len(gpus) == 1
            and isinstance(gpus[0], int) and not isinstance(gpus[0], bool)
            and gpus[0] == gpu
        )
        if not valid_gpus:
            # 不应出现：同域租约被合并到了其它卡。不贸然 release，避免误释放另一张卡正在用的租约。
            raise LeaseError("中心返回的租约 GPU 与申请不一致")
        expires_at = data.get("expires_at")
        expires_ok = (
            isinstance(expires_at, (int, float)) and not isinstance(expires_at, bool)
            and float(expires_at) > 0
        )
        if not expires_ok:
            # 没有有效到期时间的租约不可用；释放后报错，避免永不续租/永不过期。
            try:
                await self.release(Lease(gpu=gpu, lease_id=lease_id, epoch=epoch, expires_at=0.0, ttl_s=ttl_s, group_id=group_id))
            except Exception:
                pass
            raise LeaseError("中心租约响应缺少有效 expires_at")
        return Lease(
            gpu=gpu,
            lease_id=lease_id,
            epoch=epoch,
            expires_at=float(expires_at),
            ttl_s=int(ttl_s),
            group_id=group_id,
        )

    async def adopt(self, payload: dict) -> dict:
        """向中心 adopt 一个 placement，返回中心响应（含 lease_id/epoch/expires_at）。"""
        try:
            r = await self._http.post(
                f"{self._base}/api/cluster/lease/adopt",
                json=payload,
                headers=self._headers(),
                timeout=35.0,
            )
        except httpx.TimeoutException as exc:
            raise AdoptError(None, "timeout") from exc
        except Exception as exc:  # noqa: BLE001
            raise AdoptError(None, type(exc).__name__) from exc
        if r.status_code != 200:
            raise AdoptError(r.status_code, f"HTTP {r.status_code}")
        try:
            data = r.json()
        except Exception as exc:
            raise AdoptError(r.status_code, "invalid_json") from exc
        if not isinstance(data, dict) or data.get("ok") is not True:
            raise AdoptError(r.status_code, "invalid_response")
        lease_id = data.get("lease_id")
        epoch = data.get("epoch")
        if not isinstance(lease_id, str) or not lease_id or isinstance(epoch, bool) or not isinstance(epoch, (int, str)):
            raise AdoptError(r.status_code, "missing_lease")
        expires_at = data.get("expires_at", 0.0)
        if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)) or float(expires_at) < 0:
            raise AdoptError(r.status_code, "bad_expires_at")
        # 响应的 shape 必须与请求一致，防止被引导到其它卡/组
        for key in ("domain", "model", "group_id"):
            if str(data.get(key) if data.get(key) is not None else "") != str(payload.get(key)):
                raise AdoptError(r.status_code, f"shape_mismatch_{key}")
        if data.get("gpus") != payload.get("gpus"):
            raise AdoptError(r.status_code, "shape_mismatch_gpus")
        if isinstance(data.get("workers"), bool) or data.get("workers") != payload.get("workers"):
            raise AdoptError(r.status_code, "shape_mismatch_workers")
        if isinstance(data.get("mem_budget_mb"), bool) or data.get("mem_budget_mb") != payload.get("mem_budget_mb"):
            raise AdoptError(r.status_code, "shape_mismatch_mem")
        return data

    async def register_objects(self, placement_id: str, objects: list[dict]) -> list[dict]:
        try:
            r = await self._http.post(
                f"{self._base}/api/cluster/objects/register",
                json={"placement_id": placement_id, "objects": objects},
                headers=self._headers(),
                timeout=20.0,
            )
        except Exception as exc:  # noqa: BLE001
            raise LeaseError(f"objects/register 失败: {type(exc).__name__}") from exc
        if r.status_code != 200:
            raise LeaseError(f"objects/register HTTP {r.status_code}")
        try:
            data = r.json()
        except Exception as exc:
            raise LeaseError("objects/register 响应不是 JSON") from exc
        items = data.get("objects") if isinstance(data, dict) else None
        if not isinstance(data, dict) or data.get("ok") is not True or not isinstance(items, list):
            raise LeaseError("objects/register 响应非法")
        return items

    async def report_objects(self, objects: list[dict]) -> bool:
        try:
            r = await self._http.post(
                f"{self._base}/api/cluster/objects/report",
                json={"objects": objects},
                headers=self._headers(),
                timeout=15.0,
            )
        except Exception as exc:  # noqa: BLE001
            raise LeaseError(f"objects/report 失败: {type(exc).__name__}") from exc
        if r.status_code != 200:
            raise LeaseError(f"objects/report HTTP {r.status_code}")
        try:
            data = r.json()
        except Exception:
            return False
        return isinstance(data, dict) and data.get("ok") is True

    async def heartbeat(self, domain: str, models: list[dict]) -> dict:
        body = {
            "domain": str(domain).upper(),
            "lease_id": "",
            "epoch": 0,
            "active_jobs": 0,
            "queue_depth": 0,
            "oldest_wait_s": 0,
            "loaded_models": [],
            "gpu_usage": {},
            "models": models,
        }
        try:
            r = await self._http.post(
                f"{self._base}/api/cluster/lease/heartbeat",
                json=body,
                headers=self._headers(),
                timeout=10.0,
            )
        except httpx.TimeoutException as exc:
            raise LeaseTimeout("心跳请求超时") from exc
        except Exception as exc:  # noqa: BLE001
            raise LeaseError(f"心跳请求失败: {type(exc).__name__}") from exc
        if r.status_code != 200:
            raise LeaseError(f"心跳失败: HTTP {r.status_code}")
        try:
            data = r.json()
        except Exception as exc:
            raise LeaseError("心跳响应不是 JSON") from exc
        if not isinstance(data, dict) or data.get("ok") is not True:
            raise LeaseError("心跳响应非法")
        return data

    async def renew(self, lease: Lease, ttl_s: int) -> float:
        data = await self._post(
            "/api/cluster/lease/renew",
            {
                "domain": self._domain,
                "lease_id": lease.lease_id,
                "epoch": lease.epoch,
                "ttl_s": int(ttl_s),
            },
        )
        expires_at = data.get("expires_at")
        if not isinstance(expires_at, (int, float)) or isinstance(expires_at, bool):
            raise LeaseError("续租响应缺少 expires_at")
        return float(expires_at)

    async def release(self, lease: Lease) -> bool:
        data = await self._post(
            "/api/cluster/lease/release",
            {
                "domain": self._domain,
                "lease_id": lease.lease_id,
                "epoch": lease.epoch,
            },
        )
        return bool(data.get("ok"))
