"""EngineCore 显存跟踪测试（不依赖 NVML/GPU）。

容器内无法把 host PID 映射到容器 PID，因此用“首次测量时最大的 GPU
进程”作为 OCR 引擎指纹；该 PID 在 sleep 后仍存在，shutdown 后消失。
"""
import src.control.gpu as gpu


def _reset(monkeypatch, procs):
    gpu.reset_engine_pid()
    monkeypatch.setattr(gpu, "_all_gpu_processes", lambda: procs)


def test_auto_tracks_largest_process(monkeypatch):
    _reset(monkeypatch, [(1, 200), (2, 16500)])
    assert gpu.measure_engine_gpu_mem_mb(auto_track=True) == 16500
    # 之后不带 auto_track 也继续读同一个 PID
    monkeypatch.setattr(gpu, "_all_gpu_processes", lambda: [(1, 200), (2, 16000)])
    assert gpu.measure_engine_gpu_mem_mb() == 16000


def test_keeps_tracked_pid_after_sleep_memory_drops(monkeypatch):
    _reset(monkeypatch, [(2, 16500)])
    assert gpu.measure_engine_gpu_mem_mb(auto_track=True) == 16500
    monkeypatch.setattr(gpu, "_all_gpu_processes", lambda: [(2, 512), (3, 9000)])
    assert gpu.measure_engine_gpu_mem_mb() == 512


def test_clears_tracked_pid_when_process_gone(monkeypatch):
    _reset(monkeypatch, [(2, 16500)])
    assert gpu.measure_engine_gpu_mem_mb(auto_track=True) == 16500
    monkeypatch.setattr(gpu, "_all_gpu_processes", lambda: [(3, 9000)])
    assert gpu.measure_engine_gpu_mem_mb() == 0
    # 清除后不会把其它域的进程误认为 OCR
    assert gpu.measure_engine_gpu_mem_mb() is None


def test_does_not_auto_track_without_flag(monkeypatch):
    _reset(monkeypatch, [(2, 16500)])
    assert gpu.measure_engine_gpu_mem_mb() is None


def test_does_not_track_small_process(monkeypatch):
    _reset(monkeypatch, [(1, 200), (2, 480)])
    assert gpu.measure_engine_gpu_mem_mb(auto_track=True) is None


def test_query_failure_returns_none_and_keeps_tracker(monkeypatch):
    """NVML 查询失败不能被当成“进程已退出/显存已释放”。"""
    _reset(monkeypatch, [(2, 16500)])
    assert gpu.measure_engine_gpu_mem_mb(auto_track=True) == 16500

    monkeypatch.setattr(gpu, "_all_gpu_processes", lambda: None)
    assert gpu.measure_engine_gpu_mem_mb() is None

    # 指纹没有被错误清除
    monkeypatch.setattr(gpu, "_all_gpu_processes", lambda: [(2, 16000)])
    assert gpu.measure_engine_gpu_mem_mb() == 16000


def _install_fake_psutil(monkeypatch, children):
    import sys
    import types

    class Proc:
        def children(self, recursive=True):
            return children

    fake = types.ModuleType("psutil")
    fake.STATUS_ZOMBIE = "zombie"
    fake.Process = lambda pid: Proc()
    monkeypatch.setitem(sys.modules, "psutil", fake)


class _Child:
    def __init__(self, name, status):
        self._name = name
        self._status = status

    def name(self):
        return self._name

    def status(self):
        return self._status


def test_engine_process_present_ignores_zombie_children(monkeypatch):
    """已退出但未回收的 VLLM 僵尸进程不算引擎仍在。"""
    _install_fake_psutil(monkeypatch, [_Child("VLLM::EngineCore", "zombie")])

    assert gpu.engine_process_present() is False


def test_engine_process_present_true_when_child_alive(monkeypatch):
    _install_fake_psutil(monkeypatch, [_Child("VLLM::EngineCore", "running")])

    assert gpu.engine_process_present() is True


def test_track_new_engine_pid_excludes_preexisting_processes(monkeypatch):
    """加载期间新出现的 PID 才算引擎；加载前已存在的其它域进程不记录。"""
    gpu.reset_engine_pid()
    monkeypatch.setattr(gpu, "engine_identity_confirmed", lambda: True)
    monkeypatch.setattr(gpu, "_all_gpu_processes", lambda: [(99, 6000)])
    before = gpu.snapshot_gpu_pids()
    monkeypatch.setattr(gpu, "_all_gpu_processes", lambda: [(99, 6000), (100, 5500)])
    gpu.track_new_engine_pid(before)
    assert gpu.measure_engine_gpu_mem_mb() == 5500

    # 引擎退出后返回 0，不会把其它域的 6000MB 当成残留
    monkeypatch.setattr(gpu, "_all_gpu_processes", lambda: [(99, 6000)])
    assert gpu.measure_engine_gpu_mem_mb() == 0


def test_track_new_engine_pid_keeps_none_when_snapshot_failed(monkeypatch):
    """加载前查询失败时宁可不记录，避免误认其它域进程。"""
    gpu.reset_engine_pid()
    gpu.track_new_engine_pid(None)
    assert gpu.measure_engine_gpu_mem_mb() is None


def test_track_new_engine_pid_requires_live_engine_child(monkeypatch):
    """本容器没有存活 VLLM 子进程时，不记录任何新 PID。"""
    gpu.reset_engine_pid()
    monkeypatch.setattr(gpu, "engine_identity_confirmed", lambda: False)
    monkeypatch.setattr(gpu, "_all_gpu_processes", lambda: [(99, 6000)])
    before = gpu.snapshot_gpu_pids()
    monkeypatch.setattr(gpu, "_all_gpu_processes", lambda: [(99, 6000), (100, 5500)])
    gpu.track_new_engine_pid(before)
    assert gpu.measure_engine_gpu_mem_mb() is None


def test_engine_identity_confirmed_tristate(monkeypatch):
    import sys
    import types

    # 无 psutil：无法判断
    monkeypatch.setitem(sys.modules, "psutil", None)
    assert gpu.engine_identity_confirmed() is None

    _install_fake_psutil(monkeypatch, [_Child("VLLM::EngineCore", "running")])
    assert gpu.engine_identity_confirmed() is True

    _install_fake_psutil(monkeypatch, [_Child("VLLM::EngineCore", "zombie")])
    assert gpu.engine_identity_confirmed() is False
