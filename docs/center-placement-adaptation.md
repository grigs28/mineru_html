# MinerU 控制器接入 Aster 中心 placement/adopt 改造进度

对应契约：Aster 0.40.23 / Agent 0.7.4，文档 `docs/OCR-PADDLEOCR中心多机接入改造要求-2026-12-17.md` §12-§14。

## 已完成（默认关闭，待维护窗口切换）
- v1.2.60：`multicard/placement.py`（`grp-...` 组 ID、`X-Aster-*` 受信头严格校验）；`LeaseClient.adopt()`/`heartbeat()`；中心模式工作请求 adopt → 同卡共享 `lease_id/epoch` + `placement_refs` 引用计数 → 指定卡加载/排队；5s 模型级心跳（`models[]` 按卡、`actual_gpus` 物理卡号、忽略 `yield_leases`）；整组 release 不带 gpus；转发到卡容器剥离受信头。
- v1.2.63：upload 同时注册 task+zip；任务完成后注册 output 对象（/output/raw/<top> 覆盖结果与 source/）；响应附 zip_ids/zip_urls。
- v1.2.62：adopt 后租约只安装一次（后端清理即 `lease_lost` 中止，不重装）；lease_mismatch 归还新租约；未分配时清理未使用租约；心跳 `yield_leases` 匹配置 `yield_requested`（拒新 placement，空闲立即卸载/退租，当前 71 优先级规则下为空）。
- v1.2.61：
  - 控制器代理流式化：`/api/upload_with_progress`、`/file_parse` 请求/响应流式（不再整包 `request.body()`/response 缓冲）；
  - 中心模式 `upload_with_progress` 响应前注册 `kind=task` 对象，将 `task_ids` 替换为全局 `obj_...` 并附 `object_ids`/`urls`；失败返回 503 `object_register_failed`；
  - 轮询任务状态变化批量 `POST /api/cluster/objects/report`；
  - 引擎 `/api/upload_with_progress`、`/file_parse` 与 08 `/api/upload`、`_submit_one` 上传改流式落盘/流式 multipart。

## 开关与配置
```dotenv
MINERU_CTRL_CENTER_PLACEMENT=0   # 切换窗口再置 1
MINERU_CTRL_WORKERS=2
MINERU_CTRL_MEM_BUDGET_MB=0
MINERU_CTRL_HEARTBEAT_INTERVAL_S=5
MINERU_CTRL_MAX_QUEUE_PER_CARD=100
```
切换前置（未完成前保持 0）：中心 `OCR.mineru` `workers_map` 改 2；70/71 节点 BFF 设置 `IMAGEHUB_NODE_OBSERVE_SKIP_DOMAINS=OCR` 并重启；释放旧 `mineru-gpu-*`/default 租约。

## 待完成
1. ~~源 PDF 注册为 `kind=output`、ZIP 注册 `kind=zip`~~（v1.2.63 已做：output 覆盖结果目录含 source/，zip 为独立对象）；`kind=asset` 可选（ZIP/output 已覆盖）。
2. 5555 控制器常驻磁盘只读结果（停 GPU 容器后 task/output/zip 可读）或明确接受停容器期间 502/503。
3. 08 工作台切中心 `/ocr/mineru/`：改读中心 `/api/tasks` 聚合列表/全局 ID；50 同域代理 `/mineru-ui/`、转发 Aster 会话 Cookie 或每用户 API Key、401 引导。
4. 维护窗口切换/验收/回滚执行（§14.3 检查单）。
