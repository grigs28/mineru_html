"""Aster 中心 placement/adopt 协议辅助：group_id、受信头解析/DTO。"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Mapping

PLACEMENT_ID_RE = re.compile(r"^plc_[A-Za-z0-9._:-]{1,127}$")
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def make_group_id(domain: str, gpus: list[int] | tuple[int, ...]) -> str:
    """与 Aster 中心一致的域级组 ID：grp- + sha256(JSON([DOMAIN, sorted(gpus)]))[:40]."""
    payload = json.dumps(
        [str(domain).upper(), sorted(int(g) for g in gpus)],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return "grp-" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:40]


@dataclass(frozen=True)
class PlacementRequest:
    placement_id: str
    request_id: str
    attempt_id: str
    domain: str
    model: str
    group_id: str
    gpus: tuple[int, ...]
    workers: int
    mem_budget_mb: int
    gpu: int

    def adopt_body(self) -> dict:
        return {
            "placement_id": self.placement_id,
            "request_id": self.request_id,
            "attempt_id": self.attempt_id,
            "domain": self.domain,
            "model": self.model,
            "group_id": self.group_id,
            "gpus": list(self.gpus),
            "workers": self.workers,
            "mem_budget_mb": self.mem_budget_mb,
        }


class PlacementRejected(Exception):
    """adopt 之前/执行之前可判定为未接单的拒绝（返回 400/429/503 not_admitted）。"""

    def __init__(self, status_code: int, placement_id: str = "", reason: str = ""):
        super().__init__(reason or "not_admitted")
        self.status_code = status_code
        self.placement_id = placement_id or ""
        self.reason = reason or "not_admitted"


def _header(headers: Mapping[str, str], name: str) -> str:
    target = name.lower()
    for key, value in headers.items():
        if str(key).lower() == target:
            return str(value).strip()
    return ""


def _parse_gpus(raw: str) -> tuple[int, ...] | None:
    raw = raw.strip()
    if not raw:
        return None
    parsed = None
    if raw.startswith("["):
        try:
            parsed = json.loads(raw)
        except Exception:
            return None
    else:
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        if parts and all(p.isdigit() for p in parts):
            parsed = [int(p) for p in parts]
    if not isinstance(parsed, list) or not parsed:
        return None
    gpus: list[int] = []
    for item in parsed:
        if isinstance(item, bool) or not isinstance(item, int) or item < 0 or item in gpus:
            return None
        gpus.append(item)
    return tuple(sorted(gpus))


def parse_placement_headers(
    headers: Mapping[str, str],
    *,
    domain: str,
    expected_model: str,
    known_gpus: set[int],
    allowed_gpus: tuple[int, ...] | list[int],
    workers: int | Mapping[int, int],
    mem_budget_mb: int,
) -> PlacementRequest:
    placement_id = _header(headers, "X-Aster-Placement-Id")
    request_id = _header(headers, "X-Aster-Request-Id")
    attempt_id = _header(headers, "X-Aster-Attempt-Id")
    model = _header(headers, "X-Aster-Model")
    group_id = _header(headers, "X-Aster-Group-Id")
    gpus_raw = _header(headers, "X-Aster-Gpus")
    workers_raw = _header(headers, "X-Aster-Workers")
    mem_raw = _header(headers, "X-Aster-Mem-Budget-Mb")

    if not PLACEMENT_ID_RE.match(placement_id):
        raise PlacementRejected(400, placement_id, "bad_placement_id")
    if not REQUEST_ID_RE.match(request_id) or not REQUEST_ID_RE.match(attempt_id):
        raise PlacementRejected(400, placement_id, "bad_request_id")
    gpus = _parse_gpus(gpus_raw)
    if gpus is None or len(gpus) != 1:
        raise PlacementRejected(400, placement_id, "bad_gpus")
    gpu = gpus[0]
    if gpu not in known_gpus or gpu not in set(int(g) for g in allowed_gpus):
        raise PlacementRejected(400, placement_id, "gpu_not_allowed")
    if model != expected_model:
        raise PlacementRejected(400, placement_id, "model_mismatch")
    expected_group = make_group_id(domain, gpus)
    if group_id != expected_group:
        raise PlacementRejected(400, placement_id, "group_mismatch")
    try:
        workers_val = int(workers_raw)
    except (TypeError, ValueError):
        raise PlacementRejected(400, placement_id, "bad_workers")
    try:
        mem_val = int(mem_raw)
    except (TypeError, ValueError):
        raise PlacementRejected(400, placement_id, "bad_mem_budget")
    if isinstance(workers, Mapping):
        expected_workers = workers.get(gpu)
        if expected_workers is None:
            raise PlacementRejected(400, placement_id, "workers_mismatch")
    else:
        expected_workers = workers
    if workers_raw.startswith("-") or workers_val != int(expected_workers):
        raise PlacementRejected(400, placement_id, "workers_mismatch")
    if mem_raw.startswith("-") or mem_val != int(mem_budget_mb):
        raise PlacementRejected(400, placement_id, "mem_budget_mismatch")
    return PlacementRequest(
        placement_id=placement_id,
        request_id=request_id,
        attempt_id=attempt_id,
        domain=str(domain).upper(),
        model=model,
        group_id=group_id,
        gpus=gpus,
        workers=workers_val,
        mem_budget_mb=mem_val,
        gpu=gpu,
    )
