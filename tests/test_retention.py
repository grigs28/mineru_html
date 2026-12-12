"""71 生命周期清理的纯逻辑测试。"""
import os
import time
from datetime import datetime, timedelta

from src.retention import plan_output_cleanup, validate_settings


def test_validate_settings_clamps():
    value = validate_settings({
        "output_days": 0,
        "output_max_gb": 999999,
        "failed_days": "bad",
        "task_days": 10,
        "unknown": 1,
    })
    assert value["output_days"] == 1
    assert value["output_max_gb"] == 100000
    assert value["failed_days"] == 7
    assert value["task_days"] == 10
    assert "unknown" not in value


def test_plan_output_cleanup_skips_active_and_keeps_new(tmp_path):
    now = datetime(2026, 12, 12, 12, 0, 0)
    old = tmp_path / "oldtask_1"
    new = tmp_path / "newtask_1"
    active = tmp_path / "activeid_1"
    for d in (old, new, active):
        d.mkdir()
        (d / "x.txt").write_text("x", encoding="utf-8")
    old_ts = time.mktime((now - timedelta(days=60)).timetuple())
    new_ts = time.mktime((now - timedelta(days=1)).timetuple())
    os.utime(old, (old_ts, old_ts))
    os.utime(new, (new_ts, new_ts))
    os.utime(active, (old_ts, old_ts))

    plan = plan_output_cleanup(
        tmp_path,
        {"output_days": 30, "output_max_gb": 100, "failed_days": 7, "task_days": 30},
        {"activeid"},
        now=now,
    )
    names = [item["name"] for item in plan["dirs"]]
    assert names == ["oldtask_1"]
    assert "activeid_1" in plan["skipped"]
