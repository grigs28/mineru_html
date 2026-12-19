# MinerU 多服务器路由（50）

给 08 WebUI 提供单一入口：`https://192.168.0.50:8443/mineru/` → 本机 `127.0.0.1:7880`，
按任务负载/轮询把新任务分发到 71 和 70 的 MinerU 入口（`5555`），并按 `task_id` 回原服务器。

- 任务创建（`/api/upload_with_progress`、`/file_parse`）：选 `active + reserved` 最少的服务器并预留名额，
  并发任务会分到两台；返回的 `task_ids` 记入 `task_id → server` 亲和表。
- 状态/Markdown/ZIP/output 原始文件：按亲和表回原服务器；路由重启后通过逐台探测恢复。
- `/api/tasks`、`/api/file_list` 聚合两台；`/api/queue/status` 任一台 running 即 running；队列启停/清理类接口广播。
- `/api/retention`：校验 `X-Maintenance-Token` 后，用各服务器自己的维护令牌转发；GET 聚合占用、设置取第一台。
- `/health` 返回两台可达性与 active/reserved 计数。

环境变量见 `deploy/router.env.example`，服务器清单见 `deploy/servers.example.json`，
systemd 与 nginx 片段见 `deploy/`。


## 请求体大小

`MINERU_ROUTER_MAX_BODY_BYTES` 默认 `0` 表示不限制（配合 nginx `client_max_body_size 0` 支持大文件上传）；请求体分块读取并落盘暂存（超过 8MiB 自动转临时文件），不整体占用内存；`MINERU_ROUTER_MIN_FREE_BYTES`（默认 1GiB）保护磁盘余量、`MINERU_ROUTER_BODY_TIMEOUT_S`（默认 300s）为分块空闲超时、`MINERU_ROUTER_SPOOL_DIR` 可指定暂存目录；`MINERU_ROUTER_BODY_TOTAL_TIMEOUT_S`（默认 3600s）为总读取时限、`MINERU_ROUTER_HEADER_TIMEOUT_S`（默认 30s）为头读取超时、`MINERU_ROUTER_MAX_CONCURRENT`（默认 128）限制并发处理线程；并发请求共享磁盘预留额度防超卖。
