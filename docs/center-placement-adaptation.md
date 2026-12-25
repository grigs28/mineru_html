# MinerU 接入 Aster 中心 placement/adopt 与 08 中心模式

对应契约：Aster 0.40.30 / Agent 0.7.4，共享文档 `docs/OCR-PADDLEOCR中心多机接入改造要求-2026-12-17.md` §12-§17（§17 为 MinerU 追加的切换申请）与 §21（GPU 热退租）。

## 当前状态
- 50 旧 `mineru-router.service`（`/mineru/` → 127.0.0.1:7880）已停止并 disable，端口 7880 关闭；外部统一经 50 Aster `/ocr/mineru/*`（HTTP 8088 / HTTPS 8443）。
- 70/71 控制器已切换 `MINERU_CTRL_CENTER_PLACEMENT=1`，按卡 placement/adopt（70 GPU0/1、71 GPU0）；BFF 跳过域为 `PADDLEOCR,OCR`。
- 08 已开启中心模式（`MINERU_UI_CENTER_MODE=1`），使用专用 Aster API Key `mineru-ui-08`，文件 `/home/grigs/aster-api-keys/mineru-ui-08.key`（0600），08 运行时注入，不进仓库/镜像/日志。
- Aster 0.40.30 热退租已启用：50/70/71 `IMAGEHUB_GPU_WARM_RELEASE=1`，70/71 控制器 `AUTO_UNLOAD=0`、`AUTO_RELEASE_LEASE=1`、`LEASE_RELEASE_GRACE_S=15`。

## 控制器（70/71，v1.2.83 起）
- 中心模式工作链路：模型级心跳（`models[]` 每卡一行，`workers=2`、`mem_budget_mb=0`、`grp-...`、物理 `actual_gpus`）→ Aster placement/adopt 共享组租约（引用计数）→ 指定卡排队（每卡 2）→ 空闲 15s 停容器、核验显存后整组 release。
- 对象注册：`/api/upload_with_progress` 响应前注册 `task + zip` 并把 `task_ids` 替换为全局 `obj_...`（附 `zip_ids`/`zip_urls`）；任务完成注册 `output` 并 `objects/report` 状态。
- v1.2.68 新增：
  - 中心模式 `GET /api/task/{local_id}` 详情注入 `_center`（`task_object_id`、`zip_object_id`、`zip_url`、`output_object_id`、`output_url`、`output_top`），供 08 定位 zip/output 对象（中心任务列表/详情本身不携带对象关联）。
  - 兼容中心重写后的查询参数：`/api/download_zip?object_id=<local_id>` 解析后改写为 `task_id=<local_id>` 再转发引擎（未知/冲突对象 400，禁止引擎无参全量打包）；`/output/raw/<top>/...` 可通过已注册 output 映射定位任务。
  - 转发引擎前剥离 `Authorization`/`X-Api-Key`/Cookie/apikey 等用户凭据。
  - 任务只读请求（详情/结果/源文件/ZIP/asset）在途引用计数 `read_refs`：期间不触发空闲卸载/退租，避免大文件下载中途容器被停；读结束刷新空闲计时重新给 15s 宽限；最长推迟 `MINERU_CTRL_READ_HOLD_MAX_S`（默认 300s）；连续只读最多把空闲计时延长 `MINERU_CTRL_READ_TOUCH_MAX_S`（默认 120s，自最近真实工作算起），避免被只读请求无限占卡。
- 宿主机持久化只读（v1.2.74）：`MINERU_CTRL_STATE_FILE`（默认 `/var/lib/mineru-controller/state.json`）保存任务元数据与 task/zip/output 对象映射；`cards.json` 的 `host_output_dir` 指向宿主机 `/app/output` 挂载。容器空闲停止/重启后，控制器仍可只读返回 `/api/task/{id}`（含 `_center`）、`/api/download_zip`（支持 `task_id=<local>` 及中心改写后的 `object_id=<local>`）、`/output/raw/<top>/...`，不启动 GPU 容器。
- 08 主动交付（v1.2.76）：08 提供内部接口 `POST /internal/ingest/task`（`X-Ingest-Token`，env `MINERU_UI_INGEST_TOKEN`，流式落盘/无大小上限/磁盘余量/安全解压/幂等）；控制器任务 completed/failed 后推送元数据+结果 ZIP+源文件到 08（`MINERU_CTRL_INGEST_URL/TOKEN`），失败退避重试，推送状态持久化（重启续推），**08 ACK 前禁止空闲卸载/退租**；08 将 `ingested` 数据作为权威副本长期保存（不自动 TTL/条数淘汰），upload 与同步 `/file_parse` 任务均可在 08 本地查看/下载源文件和结果。
- 08 ingest 鉴权：中间件在 multipart 解析前校验 `X-Ingest-Token`，未鉴权不落盘；env：`MINERU_UI_INGEST_TOKEN`（与控制器共享）、可选 `MINERU_UI_INGEST_MAX_BYTES=0`、`MINERU_UI_INGEST_MIN_FREE_BYTES`（默认 1GiB）。
- GPU 热退租（Aster 0.40.30 §21，v1.2.83/v1.2.84/v1.2.85；v1.2.91 增加能力字段）：
```dotenv
MINERU_CTRL_AUTO_UNLOAD=0
MINERU_CTRL_AUTO_RELEASE_LEASE=1
MINERU_CTRL_LEASE_RELEASE_GRACE_S=15
MINERU_CTRL_FULL_VRAM_RELEASE=1
```
  空闲 15s 只释放中心租约并进入 `loaded_hot`（保留容器/模型/显存）；同域新 placement 先确认控制面 loaded 重试通过且目标 GPU 无其它非自有进程（必要时仅对目标 GPU 调 cleaner），健康则跳过 cleaner/start/load 直接绑定新租约（容器 PID 不变），不健康先完整卸载/停容器/核验再冷加载，清理失败保留租约进 error；`/control/unload` 支持 `{"gpus":[gpu]}` 按 GPU 清理并清 warm 标记（未知/非法 400，body≤4KiB），`{}` 保持全局；正在工作的卡（活跃/排队任务、在途请求、在途读、待推送结果）拒绝卸载返回 409，租约丢失时设置 `lease_lost_pending`、心跳 `available=false`、拒绝新 placement，工作结束后自动清理；warm 存活 watchdog 每 5s 检查（单次失败重试后清理），外部 stop/kill 后回落 idle；`CardCleaner` 图像释放带 `{"gpus":[gpu],"domain":"OCR"}`。
  v1.2.85 收尾：placement 准入与 `pending_adopts` 登记在调度锁内原子完成；adopt 返回与等待循环复查 `lease_lost_pending`（期间丢失则拒绝并归还新租约）；`pending_adopts` 持续到 placement 真正拿到名额；`loaded_hot` 上仍有租约时只串行重试带 `release_retry_at` 的遗留退租，不误释放新 adopt 租约；健康/存活检查 3 次短重试；热复用不健康卸载成功后回退 `idle`；`_container_running` 取消时也回收子进程；cleaner 域取 `settings.domain`。
  v1.2.91：`/control/health`（以及 `/health`/`/status`）返回 `scoped_unload: true`，供 Aster 0.40.32+ 跨卡能力预检自动选择 scoped `/control/unload {"gpus":[...]}`；响应仍为 `{"ok":true,"cards":[...]}`，409 busy 不变。
  上线：代码部署后与 Aster `IMAGEHUB_GPU_WARM_RELEASE` 同窗口写入上述 env 并重启控制器；验证同域 15s lease 清空但容器/显存保留、下次请求容器 PID 不变且耗时明显下降；跨域 IMG/TTS/ASR 触发 Aster prepare 调 `/control/unload` 清目标卡。回滚：同窗口改 `AUTO_UNLOAD=1`、`AUTO_RELEASE_LEASE=0` 重启，恢复 15s 空闲卸载+完整释放。
- 引擎冷加载超时（v1.2.99）：引擎控制面 `DEFAULT_LOAD_TIMEOUT_S` 默认由 175s 提高到 300s（`MINERU_CONTROL_LOAD_TIMEOUT_S` 可调），覆盖双模型首次冷加载约 210s；代理层取消等待懒加载时回收 inflight/placement 引用。
- 懒加载安全保护（v1.2.100）：取消等待加载时回收 `worker_inflight`，`_cleanup` 幂等 shield；存在 `worker_load_tasks` 在途时所有空闲退租/卸载路径跳过，避免加载中停容器。
- 多模型按需加载（v1.2.98）：每卡 2 个模型实例（每实例 2 并发、总容量 4）；冷启动/前 2 并发只加载主实例 A，第 3 个并发（A 满载）才加载 B，且必须等 A 加载完成后串行加载；同实例并发触发共享一次加载；热复用只校验已加载实例；全量卸载清理全部实例并重置状态。
- 多模型实例（v1.2.97）：`cards.json` 每卡支持 `workers[]` 多实例（每实例 `concurrency:2`，2 实例合成 4 并发）；心跳 `workers` 按容量之和上报，placement 头按卡容量校验；`/control/load|unload|health` 和容器 start/stop/restart/显存确认覆盖全部实例；上传按最闲实例负载均衡，任务详情/下载/输出按 `task_worker` 回原实例并持久化。生产 70/71 已部署每 GPU 2 个容器（24G/4CPU），Aster 中心 OCR/mineru `workers_map`/`workers` 需同步为 4。
- 切换配置：
```dotenv
MINERU_CTRL_CENTER_PLACEMENT=1
MINERU_CTRL_LISTEN_HOST=127.0.0.1   # Agent 走本机回环；关闭 5555 外部直连
MINERU_CTRL_WORKERS=2
MINERU_CTRL_MEM_BUDGET_MB=0
```

## 08 工作台（v1.0.55 起）
环境变量（生产切换时设置）：
```dotenv
MINERU_UI_CENTER_MODE=1
MINERU_API_URL=https://192.168.0.50:8443/ocr/mineru
MINERU_ASTER_API_KEY=<从 0600 Key 文件读取，勿写入仓库/镜像/日志>
```
- 鉴权：中心模式下所有上游请求带 `X-Api-Key`，禁止跟随重定向；不做用户隔离，所有对象归属 `mineru-ui-08` Key owner。
- 任务列表：分页读中心 `/api/tasks`（`limit=200` 循环），按全局 `obj_...` ID 去重；本机上传任务通过 `upstream_id` 关联并保留本地 `task_id`/filename/size/源文件；外部任务按需读取中心详情补 filename/size/result_path。
- 结果缓存：后台循环对 completed 任务读取详情 `_center.zip_object_id`，用 `/ocr/mineru/api/download_zip?object_id=obj_zip` 流式下载（默认不限制大小、保留磁盘余量、ZIP 安全解压且强制条目位于预期结果前缀下），同时缓存 08 自己上传的任务（按 upstream_id）与外部 API 任务；源 PDF 来自 ZIP 内 `source/`（本机上传任务优先本地上传源文件）。
- 查看/下载：markdown / asset / source / download 优先 08 本地缓存；缺失时按需拉取一次中心详情并缓存；下载与批量下载改用临时文件流式打 ZIP，不把 GB 级内容读进内存。
- 中心模式不再调用未登记接口：上传不调 `/api/queue/status|start`（引擎上传自动起队列），设置页不调 `/api/retention`。
- 列表/文件管理（v1.0.59）：任务队列按最新任务置顶（创建/上传时间倒序，兼容外部/ingest 任务缺 `created_at` 时回落 `upload_time`/`start_time` 等）；文件管理抽屉每条记录展示“开始时间”和“转换时间”（转换耗时 = 结束时间 − 开始时间，处理中实时计算，未开始显示 `-`）。
- 统一认证（v1.0.64）：08 UI 接入 yz-login（app_id=15，已注册 `http://192.168.0.8:5560`）：`GET /` 无有效签名会话时 302 至 `YZ_LOGIN_URL/login?from=id:15`，回调 `/?ticket=...`（兼容 `/callback`）验票后写 `mineru_ui_session`（HMAC、HttpOnly、12h）并回 `/`；`/api/auth/me` 返回当前用户，前端显示真实用户名；`/logout` 清本地 Cookie 并跳 `YZ_LOGIN_URL/logout?from=id:15`。仅保护 UI 根页面，现有 `/api/*`、`/internal/ingest/task`、`/health`、`/static/*` 全部保持匿名放行。env：`YZ_LOGIN_URL`、`YZ_APP_ID=15`、`YZ_APP_SECRET`（yz-login 应用 15 密钥，0600；ticket 校验带 app_id/app_secret 绑定应用，缺失 fail-closed）、`SESSION_SECRET`（0600，需持久固定）；ticket 校验异常日志只记类型/状态码，`httpx`/`httpcore` logger 设为 WARNING，避免查询参数中的 ticket/app_secret 出现在日志（yz-login 校验接口目前仅接受 GET query 参数，其自身请求日志已对 ticket/app_secret 脱敏）。
- 新建解析页（v1.0.60）：保留左栏（队列/文件管理/上传入口），右侧主区域提供“MinerU · 新建解析”页：拖拽区/已选文件列表 + 解析设置（解析档位、文件统计、开始解析）；选文件先暂存、客户端校验 PDF/图片扩展名（不限制 1GB），提交时逐文件上传并展示每行状态，全部成功返回队列并选中新任务，部分失败可重试。
- 提交重试（v1.0.62）：08 后台 `_submit_one` 对明确未创建任务的临时性失败自动重试 3 次，默认间隔 10s/20s/30s（覆盖约 60s 维护窗口）：HTTP 429、HTTP 503 且 JSON 明确带 `reason`（如 Aster placement `no_candidate`）或 `retryable=true`、连接失败/连接超时；HTTP 502/504、无明确 reason 的 503 归为 `upstream_ambiguous`，200 无 task_ids 为 `upstream_invalid_response`，均不自动重试并提示先确认任务列表；400/401/403/404/413 立即失败，读/写超时为 `upstream_timeout`。重试不阻塞 worker：持久化 `submit_attempts`/`last_submit_error`/`next_retry_at`，延迟定时任务到期重新入队（v1.0.63 起定时器按任务键控并在重试/删除/重调度时取消，携带 `attempt_no` 校验且检查 `_submit_inflight`/状态，旧定时器不会复活新尝试；`_submit_one` 仅接受 uploaded 或到期 submitting），UI 显示等待重试；环境变量 `MINERU_UI_SUBMIT_RETRIES`、`MINERU_UI_SUBMIT_RETRY_DELAYS_S` 可调。
- 删除仍为 08 本地隐藏 + 清缓存（不删引擎/中心数据），支持 `obj_<32hex>` 外部任务 ID；节点/引擎按已有 retention 清理。
- 列表性能（v1.0.67）：`/api/tasks` 本地任务优先用本地元数据/推送缓存拼装，不再逐条串行查中心详情；无缓存条目进入并发补全池（≤`MINERU_UI_CENTER_LIST_DETAIL_MAX`，默认 50，8 并发），终态中心详情缓存 TTL 默认 300s（`MINERU_UI_CENTER_TERMINAL_TTL_S`）。
- 已知限制：缓存容量默认 `MINERU_UI_EXTERNAL_CACHE_MAX=500`、TTL 30 天（需要保留全量时调大/按磁盘规划）；中心对象索引无 TTL，删除契约仍待 Aster 后续定义；控制器容器停后若 08 尚未缓存且节点不可达，内容接口返回 404/502（08 会提示尚未缓存）。

## 切换窗口顺序（与 §17 对应）
1. 部署控制器 v1.2.68 与 08 v1.0.55（保持开关关闭）。
2. 准备 08 运行时 env（`MINERU_UI_CENTER_MODE=1`、中心 URL、Key 文件注入），停旧 `/mineru/` 依赖。
3. 同一窗口：70/71 设置 `CENTER_PLACEMENT=1`、`LISTEN_HOST=127.0.0.1` 重启控制器；BFF 改 `IMAGEHUB_NODE_OBSERVE_SKIP_DOMAINS=PADDLEOCR,OCR` 重启；确认中心 `/api/cluster/status` 3 条 OCR models（70 GPU0/1、71 GPU0）。
4. 重启 08 加载中心 env；验证上传/列表/预览/源 PDF/下载；6 并发按 2/2/2 分布、共享租约、15s 整组 release。
5. 通知外部调用方迁移 `/ocr/mineru/*` + Aster 认证；清理 50 nginx `/mineru/` location（删除或 301）。
6. 回滚：同窗口停中心新请求 → 等引用归零释放新组租约 → 控制器恢复 `CENTER_PLACEMENT=0`/监听、BFF 移除 OCR skip、08 恢复旧 env；禁止新旧双轨。
