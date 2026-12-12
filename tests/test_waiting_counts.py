"""控制面 busy 计数：PENDING 也要算 waiting。"""
from datetime import datetime, timedelta

from src.task.manager import TaskManager
from src.task.models import TaskInfo, TaskStatus


def _task(task_id, status):
    info = TaskInfo(task_id, f"{task_id}.pdf", datetime.now())
    info.status = status
    return info


def test_count_waiting_includes_pending_and_queued():
    manager = TaskManager()
    manager.tasks = {
        "pending": _task("pending", TaskStatus.PENDING),
        "queued": _task("queued", TaskStatus.QUEUED),
        "processing": _task("processing", TaskStatus.PROCESSING),
        "done": _task("done", TaskStatus.COMPLETED),
    }
    assert manager.count_waiting() == 2


def test_stale_pending_does_not_block_unload():
    """超过宽限期的孤儿 PENDING 不应永久阻塞 unload。"""
    manager = TaskManager()
    stale = _task("stale", TaskStatus.PENDING)
    stale.upload_time = datetime.now() - timedelta(minutes=10)
    fresh = _task("fresh", TaskStatus.PENDING)
    manager.tasks = {"stale": stale, "fresh": fresh}
    assert manager.count_waiting() == 1
