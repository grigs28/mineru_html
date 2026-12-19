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


def _sparse_file(path, size):
    """创建逻辑大小 size 的稀疏文件，避免测试写满磁盘。"""
    with open(path, "wb") as f:
        f.truncate(size)


def test_fresh_file_parse_dir_counts_toward_quota(tmp_path):
    """未过期的 file_parse 目录不可删，但必须计入容量，否则配额可被绕过。"""
    now = datetime(2026, 12, 12, 12, 0, 0)
    half_gib = 600 * 1024**2
    fresh = tmp_path / "file_parse_fresh"
    old = tmp_path / "task_old"
    fresh.mkdir()
    old.mkdir()
    _sparse_file(fresh / "blob.bin", half_gib)
    _sparse_file(old / "blob.bin", half_gib)
    fresh_ts = time.mktime((now - timedelta(days=1)).timetuple())
    old_ts = time.mktime((now - timedelta(days=10)).timetuple())
    os.utime(fresh, (fresh_ts, fresh_ts))
    os.utime(old, (old_ts, old_ts))

    plan = plan_output_cleanup(
        tmp_path,
        {"output_days": 30, "output_max_gb": 1, "failed_days": 7, "task_days": 30},
        set(),
        now=now,
    )

    # 两个目录合计 1.2 GiB，超过 1 GiB 配额：保留新的 file_parse，最旧的 task_old 被淘汰
    assert [item["name"] for item in plan["dirs"]] == ["task_old"]
    assert "file_parse_fresh" not in [item["name"] for item in plan["dirs"]]
    assert plan["usage_bytes"] >= half_gib * 2


def test_file_parse_result_dir_obeys_output_days_and_active_skip(tmp_path):
    now = datetime(2026, 12, 12, 12, 0, 0)
    old = tmp_path / "file_parse_old"
    active = tmp_path / "file_parse_active"
    for d in (old, active):
        d.mkdir()
        (d / "x.txt").write_text("x", encoding="utf-8")
    old_ts = time.mktime((now - timedelta(days=60)).timetuple())
    os.utime(old, (old_ts, old_ts))
    os.utime(active, (old_ts, old_ts))

    plan = plan_output_cleanup(
        tmp_path,
        {"output_days": 30, "output_max_gb": 100, "failed_days": 7, "task_days": 30},
        {"file_parse_active"},
        now=now,
    )
    assert [item["name"] for item in plan["dirs"]] == ["file_parse_old"]
    assert "file_parse_active" in plan["skipped"]
