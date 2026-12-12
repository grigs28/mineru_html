"""控制面 busy 计数：PENDING 也要算 waiting。"""
from datetime import datetime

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
