"""测量 OCR 引擎进程的显存。

容器内无法把 NVML 的 host PID 映射回容器 PID（/proc 的 NSpid
只显示容器 PID），因此用“首次测量时最大的 GPU 进程”作为
EngineCore 指纹：

- 启动/加载完成时 ``auto_track=True``，记录最大 GPU 进程 PID；
- sleep 后同一 PID 仍在，继续读它的残留显存；
- shutdown 后 PID 消失，返回 0 并清除指纹；
- 之后不会把其它域的大进程误认为 OCR。
"""
from __future__ import annotations

from typing import Optional

from .service import UNLOAD_GPU_THRESHOLD_MB

_tracked_engine_pid: Optional[int] = None


def reset_engine_pid() -> None:
    global _tracked_engine_pid
    _tracked_engine_pid = None


def _all_gpu_processes() -> list[tuple[int, int]]:
    """返回所有 GPU 计算进程的 (host_pid, used_mb)。"""
    try:
        import pynvml
    except Exception:
        return []

    result: list[tuple[int, int]] = []
    try:
        pynvml.nvmlInit()
        for index in range(pynvml.nvmlDeviceGetCount()):
            handle = pynvml.nvmlDeviceGetHandleByIndex(index)
            for proc in pynvml.nvmlDeviceGetComputeRunningProcesses(handle):
                result.append(
                    (int(proc.pid), int(proc.usedGpuMemory or 0) // (1024 * 1024))
                )
    except Exception:
        return []
    finally:
        try:
            pynvml.nvmlShutdown()
        except Exception:
            pass
    return result


def measure_engine_gpu_mem_mb(auto_track: bool = False) -> Optional[int]:
    global _tracked_engine_pid

    procs = _all_gpu_processes()

    if _tracked_engine_pid is not None:
        for pid, used_mb in procs:
            if pid == _tracked_engine_pid:
                return used_mb
        # 指纹进程已退出（shutdown / 崩溃）：清除，返回 0
        _tracked_engine_pid = None
        return 0

    if not auto_track:
        return None

    candidates = [
        (pid, used_mb)
        for pid, used_mb in procs
        if used_mb >= UNLOAD_GPU_THRESHOLD_MB
    ]
    if not candidates:
        return None

    pid, used_mb = max(candidates, key=lambda item: item[1])
    _tracked_engine_pid = pid
    return used_mb
