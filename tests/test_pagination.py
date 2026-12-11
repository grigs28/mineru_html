#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""文件列表分页测试（每页 100）

分页数学集中在 static/js/utils.js 的 MinerUUtils.paginate，便于不依赖浏览器直接验证。
"""

import json
import shutil
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).parent.parent
UTILS_JS = REPO_ROOT / "static/js/utils.js"
APP_JS = REPO_ROOT / "static/js/app.js"
INDEX_HTML = REPO_ROOT / "static/index.html"


def _run_node_pagination(cases):
    node = shutil.which("node")
    if not node:
        import pytest
        pytest.skip("node 不可用，跳过分页数学测试")

    # 安全说明：仅加载本仓库受信任的 static/js/utils.js（测试用途），不执行任何外部输入。
    script = r"""
const fs = require('fs');
const vm = require('vm');
global.window = {};
vm.runInThisContext(fs.readFileSync(process.argv[1], 'utf8'));
const U = window.MinerUUtils;
const cases = JSON.parse(process.argv[2]);
console.log(JSON.stringify(cases.map(c => U.paginate(c.total, c.page, c.pageSize))));
"""
    res = subprocess.run(
        [node, "-e", script, str(UTILS_JS), json.dumps(cases)],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"node 执行失败: {res.stderr}"
    return json.loads(res.stdout)


def test_paginate_math():
    """1848 条、每页 100 → 19 页；页码越界自动收敛到有效范围。"""
    cases = [
        {"total": 1848, "page": 1, "pageSize": 100},
        {"total": 1848, "page": 2, "pageSize": 100},
        {"total": 1848, "page": 19, "pageSize": 100},
        {"total": 1848, "page": 99, "pageSize": 100},
        {"total": 1848, "page": 0, "pageSize": 100},
        {"total": 0, "page": 1, "pageSize": 100},
        {"total": 100, "page": 1, "pageSize": 100},
        {"total": 101, "page": 2, "pageSize": 100},
    ]
    r = _run_node_pagination(cases)

    assert r[0] == {"page": 1, "pageSize": 100, "totalPages": 19, "total": 1848,
                    "start": 0, "end": 100, "hasPrev": False, "hasNext": True}
    assert (r[1]["start"], r[1]["end"]) == (100, 200)
    assert (r[2]["start"], r[2]["end"], r[2]["hasNext"]) == (1800, 1848, False)
    assert r[3]["page"] == 19, "页码超过总页数应收敛到最后一页"
    assert r[4]["page"] == 1, "页码小于 1 应收敛到第一页"
    assert (r[5]["totalPages"], r[5]["start"], r[5]["end"], r[5]["hasNext"]) == (1, 0, 0, False)
    assert (r[6]["totalPages"], r[6]["hasNext"]) == (1, False), "刚好 100 条应为 1 页"
    assert (r[7]["totalPages"], r[7]["start"], r[7]["end"]) == (2, 100, 101)


def test_app_uses_pagination():
    """应用层：每页 100，且只渲染当前页。"""
    src = APP_JS.read_text(encoding="utf-8")
    assert "this.pageSize = 100" in src
    assert "MinerUUtils.paginate" in src
    assert "renderPagination" in src
    assert "pageFiles" in src


def test_pagination_controls_present():
    """文件列表 DOM 含上/下一页与页码信息容器。"""
    html = INDEX_HTML.read_text(encoding="utf-8")
    for token in ("cardsPagination", "prevPageBtn", "nextPageBtn", "pageInfo"):
        assert token in html, f"index.html 缺少分页控件: {token}"
