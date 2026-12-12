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


def snapshot_gpu_pids() -> Optional[set[int]]:
    """加载前记录当前 GPU 进程集合，用于识别加载期间新出现的引擎进程。"""
    procs = _all_gpu_processes()
    if procs is None:
        return None
    return {pid for pid, _ in procs}


def track_new_engine_pid(before: Optional[set[int]]) -> None:
    """记录加载期间新出现的最大 GPU 进程。

    只接受加载前不存在的 PID，避免在其它域（如 PaddleOCR）已占卡时，
    把别人的进程误记为 MinerU 引擎。加载前查询失败则不记录（宁缺勿错）。
    """
    global _tracked_engine_pid
    if before is None:
        return
    # 身份校验：本容器必须确有存活的 VLLM::EngineCore 子进程。
    # 跨 PID namespace 无法把 NVML 的 host PID 映射回容器 PID，
    # 因此用“加载期间新出现 + 本容器引擎子进程存在”双重条件收敛误认；
    # 无法判断（None）时不记录，宁缺勿错。
    if engine_identity_confirmed() is not True:
        return
    procs = _all_gpu_processes()
    if procs is None:
        return
    candidates = [
        (pid, used_mb)
        for pid, used_mb in procs
        if pid not in before and used_mb >= UNLOAD_GPU_THRESHOLD_MB
    ]
    if not candidates:
        return
    pid, _ = max(candidates, key=lambda item: item[1])
    _tracked_engine_pid = pid


def _all_gpu_processes() -> Optional[list[tuple[int, int]]]:
    """返回所有 GPU 计算进程的 (host_pid, used_mb)。

    查询失败返回 ``None``，与“成功查询但列表为空”严格区分；
    否则会把 NVML 故障误判为显存已释放（fail-open）。
    """
    try:
        import pynvml
    except Exception:
        return None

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
        return None
    finally:
        try:
            pynvml.nvmlShutdown()
        except Exception:
            pass
    return result


def engine_process_present() -> bool:
    """显存查询失败时，用 EngineCore 子进程是否仍在作为兜底证据。

    无法确认时一律返回 True（fail closed），宁可让 unload 报错，
    也不能把仍占着显卡的引擎误报为已释放。
    """
    try:
        import os
        import psutil
    except Exception:
        return True
    try:
        children = psutil.Process(os.getpid()).children(recursive=True)
    except Exception:
        return True
    for child in children:
        try:
            # 已退出但未回收的僵尸进程不算“仍在运行”
            if child.status() == psutil.STATUS_ZOMBIE:
                continue
            if child.name().startswith("VLLM::"):
                return True
        except Exception:
            return True
    return False


def engine_identity_confirmed() -> Optional[bool]:
    """引擎身份确认（仅用于记录指纹）：

    True = 本进程确有存活的 VLLM::EngineCore 子进程；
    False = 明确没有；None = 无法判断（缺 psutil / 查询异常）。
    与 unload 的 fail-closed 探针分开，避免把“未知”当成“有引擎”。
    """
    try:
        import os
        import psutil
    except Exception:
        return None
    try:
        children = psutil.Process(os.getpid()).children(recursive=True)
    except Exception:
        return None
    for child in children:
        try:
            if child.status() == psutil.STATUS_ZOMBIE:
                continue
            if child.name().startswith("VLLM::"):
                return True
        except Exception:
            return None
    return False


def measure_engine_gpu_mem_mb(auto_track: bool = False) -> Optional[int]:
    global _tracked_engine_pid

    procs = _all_gpu_processes()
    if procs is None:
        # NVML 故障：不能当成“进程已退出/显存已释放”
        return None

    if _tracked_engine_pid is not None:
        for pid, used_mb in procs:
            if pid == _tracked_engine_pid:
                return used_mb
        # 成功枚举且指纹进程不在：确实退出了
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
