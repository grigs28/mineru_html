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


@dataclass
class Lease:
    gpu: int
    lease_id: str
    epoch: int
    expires_at: float
    ttl_s: int
    group_id: str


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
