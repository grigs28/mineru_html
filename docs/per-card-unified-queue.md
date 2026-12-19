# 每卡统一队列（2 运行、其余等待）与源 PDF 存到 08（v1.2.53）

## 1. 每卡统一队列
- 每个 MinerU 容器对应一张 GPU 卡，引擎内使用单一 `TaskManager.card_slots = asyncio.Semaphore(2)`；
- UI 上传任务、`/api/upload_with_progress`、`/file_parse` 全部共用这 2 个槽位；不再有 `ui_slots` + `api_slots` 各 2（总 4）的绕过路径；
- `/file_parse` 每个文件先登记 `TaskInfo` 为 `queued`（消息“等待GPU槽位”，`queue_position` 按上传时间排序），拿到槽位后才置 `processing`；未拿到槽位的任务不会显示为解析中；
- 同步 `/file_parse` 标记 `kind=direct`，不会被上传任务 worker 取走；
- worker 仅在本道有排队任务时才申请槽位，避免空闲占槽；
- 控制面 `active_requests` 只统计进入 `parse_pdf` 的任务，`waiting_requests = TaskManager.count_waiting()` 包含排队的 direct/上传任务；
- 控制器 `MINERU_CTRL_PER_CARD_CAPACITY` 默认改为 `2`；健康接口每卡字段：
  - `running_tasks` / `active`：实际执行中（`processing`）任务数；
  - `queued_tasks`：等待槽位（`pending`/`queued`）任务数；
  - `serving` = 所有卡执行中任务数之和；`waiting` = 控制器等待租约/加载的请求数 + 各卡 `queued_tasks`；
  - `busy = inflight + active_tasks` 仍用于空闲停容器判断，队列有任务时不会触发 15 秒空闲释放。

## 2. 源 PDF 到 08
### 引擎侧
- `/file_parse` 成功解析后：结果目录保留，并将该上传文件的原始内容写入 `<result_path>/source/<清洗后的文件名>`；
- `/api/upload_with_progress` 与 legacy `process_tasks_background`：解析成功后在 `<result_path>/source/<清洗后的文件名>` 保存源文件，再删除原根目录上传文件；
- 结果 ZIP（`/api/download_zip?task_id=`）自然包含 `source/` 目录，无需新增接口。

### 08 工作台
- 后台外部任务缓存（见 `docs/external-api-task-cache.md`）解压结果 ZIP 时一并将 `source/` 缓存到 `/app/data/external_results/<task_id>/<rel>/source/`；
- 缓存元数据 `source_available=true`；`GET /api/task/{id}/source` 对外部缓存任务从本地缓存返回源文件（按后缀设置 Content-Type，使用清洗后的文件名）；
- 前端选择外部任务时：`source_available=true` 则在左栏加载源 PDF，否则才显示“外部 API 任务没有本地源文件”提示；
- 删除/清除外部任务时源文件随缓存目录一起清理；TTL / 数量上限同样覆盖源文件。

## 3. 限制
- 08 本地上传任务（UI 上传）源文件原本就在 08 `/app/data/uploads`；结果仍走上游接口，容器空闲停止期间状态/结果读取不可用的问题尚未在本版处理；
- 同步 `/file_parse` 排队等待会一直占用 HTTP 连接（每卡最多 2 个运行，其余等待）；批量场景建议使用 `/api/upload_with_progress` 或调大客户端超时；
- 30 个任务跨 71/70 三卡的均衡分发仍依赖后续中心 placement / 50 router 按卡 work 数分发改造；本版解决的是单卡内统一队列与 2 并发上限。
