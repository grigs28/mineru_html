"""GET /api/task/{id} 的等待/排队字段测试。"""
from datetime import datetime, timedelta

from fastapi.testclient import TestClient

from src.task.manager import TaskManager
from src.task.models import TaskInfo, TaskStatus


def _task(status: TaskStatus = TaskStatus.PENDING) -> TaskInfo:
    task = TaskInfo("t1", "sample.pdf", datetime.now())
    task.status = status
    return task


def test_to_status_dict_pending_is_waiting_but_not_queued():
    payload = _task(TaskStatus.PENDING).to_status_dict()
    assert payload["waiting"] is True
    assert payload["queued"] is False
    assert payload["queue_position"] is None


def test_to_status_dict_queued_has_position():
    payload = _task(TaskStatus.QUEUED).to_status_dict(queue_position=3)
    assert payload["waiting"] is True
    assert payload["queued"] is True
    assert payload["queue_position"] == 3


def test_to_status_dict_processing_is_not_waiting():
    payload = _task(TaskStatus.PROCESSING).to_status_dict()
    assert payload["waiting"] is False
    assert payload["queued"] is False
    assert payload["queue_position"] is None


def test_queue_position_is_fcfs_and_none_for_non_queued():
    tm = TaskManager()
    base = datetime.now()
    ids = [tm.create_task(f"{i}.pdf") for i in range(3)]
    tm.tasks[ids[0]].upload_time = base
    tm.tasks[ids[1]].upload_time = base + timedelta(seconds=1)
    tm.tasks[ids[2]].upload_time = base + timedelta(seconds=2)
    tm.tasks[ids[0]].status = TaskStatus.QUEUED
    tm.tasks[ids[1]].status = TaskStatus.QUEUED
    tm.tasks[ids[2]].status = TaskStatus.PROCESSING

    assert tm.get_queue_position(ids[0]) == 1
    assert tm.get_queue_position(ids[1]) == 2
    assert tm.get_queue_position(ids[2]) is None


def test_api_task_status_includes_waiting_fields():
    import gradio_app

    gradio_app.task_manager.tasks.clear()
    task_id = gradio_app.task_manager.create_task("api-waiting.pdf")
    gradio_app.task_manager.tasks[task_id].status = TaskStatus.QUEUED

    client = TestClient(gradio_app.app)
    r = client.get(f"/api/task/{task_id}")

    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "queued"
    assert body["waiting"] is True
    assert body["queued"] is True
    assert body["queue_position"] == 1
