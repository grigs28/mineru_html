# 外部 API 任务结果缓存到 08 工作台（v1.2.53）

## 背景
通过 50 路由 / 71 / 70 直接调用 API（`/file_parse`、`/api/upload_with_progress`）创建的任务，会汇总显示在 08 工作台（`http://192.168.0.8:5560/`）。此前这些任务：

- 引擎侧 `/file_parse` 不保留结果目录，任务完成后无法在 08 查看结果；
- 引擎容器空闲 15 秒后会 `docker stop` 全释放显存，容器内存任务列表丢失，08 列表中的外部任务随之消失。

## 实现

### 引擎侧
- `/file_parse` 每个上传文件登记 `TaskInfo`（origin=api）；成功解析时保留结果目录并设置 `TaskInfo.result_path`，失败/被控制面拒绝的请求立即清理请求目录。
- 保留的 `file_parse_*` 目录由生命周期清理（`output_days` / `output_max_gb`）回收。
- `/api/download_zip?task_id=<id>` 优先按 `TaskInfo.result_path` 定位结果目录，兼容文件目录名不含 task_id 的情况。

### 08 工作台（mineru_ui）
- 后台同步循环（`MINERU_UI_EXTERNAL_CACHE_INTERVAL_S`，默认 3 秒）拉取上游 `/api/tasks`，对状态为 `completed` 且有 `result_path` 的外部任务：
  1. 流式下载 `/api/download_zip?task_id=<id>`（流式下载到临时文件；`MINERU_UI_EXTERNAL_ZIP_MAX_BYTES=0` 默认不限制大小；按实际写入字节计量，保留 `MINERU_UI_EXTERNAL_MIN_FREE_BYTES` 默认 1GiB 磁盘余量）；失败记录按任务 id + result_path 指数退避（上限 `MINERU_UI_EXTERNAL_CACHE_RETRY_MAX_S`，默认 300 秒），成功后清除失败记录；
  2. 安全解压到 `/app/data/external_results/<task_id>/`（拒绝绝对路径/`..`/反斜杠/符号链接；解压总量默认不限制，可通过 `MINERU_UI_EXTERNAL_ZIP_MAX_BYTES` 设置上限）；
  3. 元数据写入 `/app/data/external_tasks.json`（最多 `MINERU_UI_EXTERNAL_CACHE_MAX`，默认 500 条，超出按缓存时间淘汰）。
- 列表接口 `/api/tasks` 与 `GET /api/task/{id}` 合并缓存任务：即使引擎容器已停止、上游任务列表为空，已缓存任务仍在 08 列表显示。
- `GET /api/task/{id}/asset`、`GET /api/task/{id}/markdown`、`GET /api/task/{id}/download` 对外部任务优先从本地缓存提供（Markdown、structured_content.json、图片、ZIP），容器停止后仍可查看/下载。
- `POST /api/download` 批量打包支持外部缓存任务。
- `DELETE /api/task/{id}`（删除/清除全部）除记入隐藏列表外，同时删除 08 本地缓存目录与元数据，不触碰引擎侧结果。

## 限制
- v1.2.53 起引擎把源 PDF 随结果保存到 `source/`，08 缓存结果后左栏可直接加载源 PDF；旧缓存（无 source 目录）仍显示无本地源文件提示。
- 缓存需在引擎容器空闲 15 秒停止前完成；结果 ZIP 过大或引擎在下载过程中被停止时，该次缓存可能失败（不影响 API 调用方返回结果）。
- `/file_parse` 成功结果目录现在保留在引擎输出目录，与普通结果目录同等受 `output_days` / `output_max_gb` 约束（配额按最旧优先淘汰）；活跃任务的目录受保护；失败请求仍立即回收。
