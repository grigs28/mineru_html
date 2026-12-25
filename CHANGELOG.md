# 更新日志

## [1.2.100] - 2026-12-25

### 🛡️ 懒加载取消清理与加载中保护（安全审查修复）
- `acquire_worker` 在等待第二模型按需加载期间被取消（CancelledError）或异常时，对称回收已预占的 `worker_inflight`，避免取消请求泄漏容量
- 代理层 `_cleanup` 改为幂等单任务 + `asyncio.shield`，客户端断开时回收 `inflight`/`worker_inflight`/`placement_refs`，二次取消也不会跳过释放
- 加载中保护：存在 `worker_load_tasks` 在途加载时，`_release_lease_keep_model`、`_unload_model_only`、`_unload_and_release`、`unload_all`、`_tick_card` 空闲卸载、`handle_lease_lost` 均拒绝/跳过卸载与退租，防止取消请求释放计费后并发停容器/抢卡
- 测试：全量 **276 passed**

## [1.2.99] - 2026-12-25

### 🐛 修复双模型懒加载冷启动超时（引擎 load 175s 过短）与请求取消 inflight 泄漏
- 根因：引擎控制面 `DEFAULT_LOAD_TIMEOUT_S=175s`，新模型容器首次冷加载（torch.compile/CUDA graph/JIT warmup）实测约 210s，导致第二模型加载被引擎自身超时取消并进入 unloading，触发并发上传请求 180s 超时
- 引擎 `DEFAULT_LOAD_TIMEOUT_S` 默认改为 **300s**，支持环境变量 `MINERU_CONTROL_LOAD_TIMEOUT_S` 覆盖；控制器 `load_timeout_s`（默认 300+10s HTTP 超时）保持不变；重建并部署 `mineru-web:1.2.99` 到 70/71 全部 6 个模型容器
- 修复代理层在 `acquire_worker` 等待懒加载期间客户端断开（CancelledError）未执行 `_cleanup` 导致 `inflight/placement_refs` 泄漏、卡长期无法空闲/退租的问题
- 测试：新增引擎默认加载超时下限测试，全量 **276 passed**

## [1.2.98] - 2026-12-25

### ⚙️ 每 GPU 双模型改为按需懒加载（前 2 并发只加载 A，第 3 并发再加载 B）
- 冷启动/首个请求仅启动并加载主模型 A（每卡默认第 1 个 worker）；前 2 个并发请求全部由 A 处理，第二模型 B 保持停止/未加载，不占用显存和内存
- 当 A 的 2 并发已满、第 3 个并发请求到达时，才触发第二模型 B 启动加载；`_activate_worker` 强制要求 A 已加载完成（`worker_loaded[0]`）后才允许加载 B；同一实例并发触发用共享任务去重，B 只加载一次
- 新增 `worker_loaded`/`worker_load_tasks` 状态：热复用只校验此前已加载模型（只加载 A 时不会顺带加载 B）；watchdog 只检查已加载实例；全量卸载/停止清理全部实例并重置状态；按需加载失败回滚 B 并返回 `worker_load_failed`
- 修复创建的新模型容器 healthcheck：统一为 `curl -f http://localhost:7860/api/version || exit 1`（否则镜像默认 `/` 在 HEADLESS 下 404 导致 unhealthy）
- 新增懒加载/串行加载/热复用保留单模型测试，全量 **275 passed**

## [1.2.97] - 2026-12-25

### ✨ 每 GPU 2 个模型实例（每个 2 并发，合计 4 并发）控制器支持
- `cards.json` 新增每卡 `workers[]` 多模型配置（`WorkerSpec`：api_url/control_url/control_token/container/host_output_dir/concurrency，默认 2）；旧单实例配置保持兼容；卡容量 = 各实例并发之和（2×2=4），heartbeat `workers` 与 placement `X-Aster-Workers` 按卡容量校验
- 控制器控制面/生命周期遍历该卡全部实例：`/control/health` 启动对账、`/control/load` 逐个加载、`/control/unload` 全部卸载、容器 start/stop/restart/显存核验覆盖全部容器；Cleaner 保护全部容器；热复用要求全部实例 loaded
- 代理层按多实例路由：上传/`file_parse` 按最闲实例负载均衡（`acquire_worker`），任务持久化 `task_worker` 归属；`/api/tasks`、`/api/file_list`、broadcast、任务详情/下载/ZIP/output raw 与宿主机输出目录按实例聚合/回原实例；`task_records` 持久化 `worker` 字段
- 测试：新增多 worker 配置/容量/placement 校验、双实例激活/健康/任务归属/输出目录/停止/代理路由测试，全量 **274 passed**
- 生产部署：70（GPU0/1 各 2 个容器：`mineru-web-0/0b`、`mineru-web-1/1b`；端口 27860-27867；输出 `/opt/mineru/web_mineru-*`）、71（`mineru-web/mineru-web-b`；端口 7860/5557、7864/7865），每容器 24G 内存/4 CPU；Aster 中心 OCR/mineru `workers_map`/`workers` 调为 4

## [1.2.96] - 2026-12-25

### ⚙️ MinerU 容器内存上限 16G → 24G
- 根因：16G cgroup 上限下 `loaded_hot` 空闲已占约 11GiB，大 PDF/2 并发峰值超过 16GiB 触发内核 OOM kill（exit 137）并导致容器重启后 `control_unloaded` 级联
- 调整：`docker/compose.yaml` `deploy.resources.limits.memory` 与 `multicard/deploy/create-containers.sh` `--memory` 改为 24G（`MemorySwap=48G`），并同步 `CLAUDE.md`；生产 70/71 的 `mineru-web*` 容器使用 `docker update --memory 24g --memory-swap 48g` 生效
- 说明：24G 为单容器上限（70 两卡最坏约 48Gi，仍在主机可用内存内）；后续需配合控制器 ready 健康校验避免 OOM 重启级联

## [1.2.95] - 2026-12-23

### 🐛 修复 08 UI 任务列表/详情长时间空白（/api/tasks 串行详情查询超时）
- 根因：中心任务累积到 1231 条、08 本地 `tasks.json` 有 1122 条带 upstream 记录且多数无本地结果缓存；`_list_tasks_center` 对每个本地任务缺少 `cached_info` 时逐条串行 `await _center_detail_cached`，导致一次 `/api/tasks` 需数分钟；浏览器 2 秒轮询占满连接，页面长期停在“选择左侧任务…”/“加载解析结果…”空态
- 修复：列表优先使用本地任务元数据 + 推送/结果缓存元数据直接拼装；无缓存条目并入并发详情补全池（上限 `CENTER_LIST_DETAIL_MAX`，信号量 8），不再逐条串行；终态（completed/failed）中心详情缓存 TTL 默认延长至 300s（`MINERU_UI_CENTER_TERMINAL_TTL_S` 可调），活动任务仍用 5s TTL
- 新增回归测试：100 条本地任务设置 `CENTER_LIST_DETAIL_MAX=5` 时详情查询 ≤5 次且全部任务返回；**UI 镜像版本 1.0.67**，全量测试全部通过

## [1.2.94] - 2026-12-22

### 🛡️ SSO 校验凭据脱敏：禁止 httpx 日志与异常文本泄漏 app_secret
- `_verify_yz_ticket` 的异常/拒绝日志不再输出异常文本或响应体（仅输出异常类型/HTTP 状态码），避免异常消息携带含 `ticket`/`app_secret` 的请求 URL
- 启动时设置 `httpx`/`httpcore` logger 级别为 WARNING，禁止调试日志打印校验 URL 查询参数；yz-login 侧 `/api/ticket/verify` 仅接受 GET query 参数（且其自身日志已将 `ticket`/`app_secret` 脱敏为 `***`），因此暂时保留参数传递，后续 yz-login 支持 Header/POST 或 HTTPS 后可切换
- **UI 镜像版本 1.0.66**；新增异常日志脱敏与 logger 级别回归测试，全量测试全部通过

## [1.2.93] - 2026-12-22

### 🛡️ SSO ticket 校验加固：绑定应用 15 与 username 校验
- `_verify_yz_ticket` 调用 yz-login `/api/ticket/verify` 时携带 `app_id` + `app_secret`（env `YZ_APP_SECRET`），由 yz-login 校验票据所属应用必须是 MinerU app 15，防止其它应用 ticket 被重放到本应用回调；未配置 `YZ_APP_SECRET` 时 fail closed 拒绝校验
- 校验响应必须包含非空字符串 `username` 才签发会话 Cookie；生产 env 增加 `YZ_APP_SECRET`（0600，不提交/不打印）
- 说明：现有 `/api/*`、`/internal/ingest/task`（已有独立 token 鉴权）、`/health`、`/static/*` 仍保持匿名/原有鉴权不变，按用户要求“不影响现有 API 调用”；仅 UI 根页面 `/` 与 `/api/auth/me` 接入会话登录
- **UI 镜像版本 1.0.65**；新增 ticket 应用绑定、缺 username、缺 secret fail-closed 测试，全量测试全部通过

## [1.2.92] - 2026-12-22

### ✨ 08 MinerU UI 接入 yz-login 统一认证（app_id=15）并实现退出登录
- 仅保护 UI 根页面 `GET /` 与新增认证端点，**现有 API 全部保持放行**：`/api/*`、`/internal/ingest/task`、`/health`、`/static/*` 等无需 Cookie，不影响外部 API、控制器 ingest 与现有前端请求
- 登录流程：未登录访问 `/` → 302 `http://192.168.0.8/login?from=id:15` → yz-login 回调 `/?ticket=...`（兼容 `/callback`）→ 后端调用 `http://192.168.0.8/api/ticket/verify` 验证一次性 ticket → 签发 HMAC 签名 HttpOnly Cookie `mineru_ui_session`（12h）→ 302 回 `/`；前端加载 `/api/auth/me` 显示真实 `display_name`（不再写死 MinerU）
- 退出登录：`/logout` 清除本地会话 Cookie 并 302 到 `http://192.168.0.8/logout?from=id:15` 清除 yz-login 会话，再回到根路径重新要求登录；前端“退出登录”按钮不再弹占位提示，改为跳转 `/logout`
- 配置：`YZ_LOGIN_URL`（默认 `http://192.168.0.8`）、`YZ_APP_ID`（默认 `15`）、`SESSION_SECRET`（生产 env 0600 持久化；未设置则启动随机生成）；新增 `/api/auth/me`（无会话返回 401）；**UI 镜像版本 1.0.64**、静态资源 `v=1031`
- 测试：新增 yz-login 根页面重定向、ticket 成功/失败、Cookie 篡改、API/静态匿名放行、`/api/auth/me`、`/logout` 与前端接线用例，全量测试全部通过

## [1.2.91] - 2026-12-21

### ✨ 控制器 health 增加 `scoped_unload: true` 能力字段（Aster 0.40.32+ 跨卡预检）
- `multicard/service.py` `health()` 返回 `scoped_unload: true`（`/control/health`、`/health`、`/status` 均可见）；Aster 0.40.33 只读探测 `/control/health` 能力字段后，在 70 双卡同时存在 MinerU warm 容器时可直接调用 `POST /control/unload {"gpus":[...]}` 做按 GPU scoped 清理，不再走容器 fallback
- 现有 scoped unload 响应保持 `{"ok":true,"cards":[...]}`（目标 GPU 精确覆盖、`ok/error/scoped` 兼容 Aster 严格校验），busy 仍返回 409；无需修改 Aster 配置
- 测试：新增 `/control/health` 断言 `scoped_unload is True`，全量测试全部通过

## [1.2.90] - 2026-12-21

### 🛡️ 提交重试定时器竞态修复（旧定时器不得复活新尝试/重复入队）
- 重试定时器改为按任务键控（`_submit_retry_timers: dict[local_id, Task]`）：同一任务重新调度时取消旧定时器；`task_retry` 手动重试、`task_delete` 删除任务时同步取消待执行定时器
- 定时器捕获调度时的 `attempt_no`，到期后仅当任务仍是 `submitting`、无 `upstream_id`、不在 `_submit_inflight`、`submit_attempts` 未变化且 `next_retry_at` 仍未被消费时才清除标记并重新入队，避免旧定时器提前触发新尝试或把 error/submitted 状态复活
- `_submit_one` 增加资格与在途守卫：仅接受 `phase=uploaded` 或已到期的 `phase=submitting`（`next_retry_at=None`），`error/submitted/等待定时器期间/重复排队` 直接忽略；提交实际逻辑移入 `_submit_one_attempt` 并用 `_submit_inflight` 防止重复在途
- **UI 镜像版本 1.0.63**；新增旧定时器不复活、定时器替换取消、等待中/错误态提交被忽略等回归用例，全量测试全部通过

## [1.2.89] - 2026-12-21

### 🛡️ 提交重试安全加固：避免重复建任务与非阻塞调度
- 收窄自动重试范围（避免 502/504/异常 200 结果未知时重复创建上游任务）：仅重试 HTTP 429、HTTP 503 且响应 JSON 明确带 `reason`（如 Aster placement `no_candidate`，在转发引擎/创建任务前拒绝）或 `retryable=true`、以及连接失败/连接超时（请求未建立）；HTTP 502/504、无明确 reason 的 503 归为 `upstream_ambiguous`，200 无 task_ids 归为 `upstream_invalid_response`，均不自动重试并提示先确认任务列表
- 重试不再在单并发 `_submit_worker` 内 sleep：改为持久化 `next_retry_at` 并通过延迟定时任务到期后重新 `_enqueue`，worker 可继续处理其它排队任务，消除 head-of-line 阻塞；定时任务纳入 `_submit_retry_timers` 并在关闭时取消；08 重启时清理重试状态重新从首次提交开始
- `_submit_one` 改为单次尝试 + `SUBMIT_RETRIES` 调度，保留 `submit_attempts`/`last_submit_error`/`next_retry_at` 持久化与 UI“等待重试”状态；提交重试默认仍为 3 次、间隔 10/20/30 秒
- **UI 镜像版本 1.0.62**；新增/更新重试、模糊网关不重试、延迟重新入队、重试状态文案等用例，全量测试全部通过

## [1.2.88] - 2026-12-21

### ✨ 08 提交 MinerU/Aster 失败自动重试（首试 + 3 次重试）
- `mineru_ui/app.py` `_submit_one` 增加提交重试：对 HTTP 429/502/503/504、连接失败/连接超时、HTTP 200 未返回 task_ids（如 Aster 维护 drain 期间 `503 no_candidate`）自动重试 3 次，默认间隔 **10s / 20s / 30s**（累计 60s，覆盖本次约 58s 维护窗口）；可通过 `MINERU_UI_SUBMIT_RETRIES`（默认 3）与 `MINERU_UI_SUBMIT_RETRY_DELAYS_S`（默认 `10,20,30`）调整
- 400/401/403/404/413 等确定性错误立即失败不重试；读/写超时（可能已进入队列）不自动重试，错误码 `upstream_timeout` 并提示先确认任务列表避免重复提交
- 重试期间任务保持提交中状态并持久化 `submit_attempts`、`last_submit_error`、`next_retry_at`，UI 状态显示“等待重试（已尝试 N 次）”；重试耗尽后才置 `failed`，每轮写入 WARNING 日志包含次数/间隔/错误详情
- **UI 镜像版本 1.0.61**；测试：新增 503 重试成功、3 次耗尽失败、4xx 不重试、200 空 task_ids/连接失败重试、读超时不重试等用例，全量测试全部通过

## [1.2.87] - 2026-12-21

### ✨ 08 WebUI 新建解析页（借鉴 PaddleOCR 上传布局，保留左栏）
- 左栏保留品牌、上传文件按钮、任务队列、文件管理与底部设置；移除左栏原有拖拽区、解析档位下拉和侧边上传状态区
- 点击左栏“上传文件”后，右侧主区域切换为“MinerU · 新建解析”页：左列拖拽区 + 已选文件列表（文件名/大小/状态/移除），右列解析设置卡片（文件统计、选择文件、**解析档位** standard/flash/basic/advanced、输出说明、粘性操作区“开始解析（N）/清除已完成”），支持返回任务队列
- 选择/拖拽文件先进入待上传列表，仅接受 PDF/图片（客户端校验扩展名，不设置 1GB 限制）；点击开始解析后按 2 并发逐文件调用 `/api/upload`，每行显示上传中百分比/已提交/失败原因，部分失败可重试，全部成功自动清除暂存、返回工作台并选中首个新任务
- 文件管理抽屉的“＋”上传按钮同样打开解析页并唤起文件选择；窄屏（≤1000px）自动单列布局；静态资源缓存参数 `v=1030`，UI 镜像版本 1.0.60
- 测试：新增布局与交互接线检查，全量测试全部通过

## [1.2.86] - 2026-12-21

### ✨ 08 WebUI 队列最新置顶 + 文件管理展示开始时间/转换时间
- 任务队列（左侧）改为按最新任务置顶：移除“处理中/排队中/已完成”状态分组排序，统一按创建/上传时间倒序（兼容 Unix 秒/毫秒与 ISO 时间，外部/ingest 任务缺 created_at 时回落 upload_time/start_time/end_time/cached_at）
- 文件管理抽屉每条记录新增“开始时间”和“转换时间”：开始时间取任务 start_time；转换时间为耗时（优先 processing_time，否则 end_time - start_time，处理中按当前时间实时计算，未开始显示 `-`）
- 文件管理列表排序同步改为最新在前；前端版本缓存参数 `v=1029`，UI 镜像版本 1.0.59
- 测试：新增 node 前端时间函数断言与静态接线检查，`tests/test_mineru_ui.py` 32 passed；全量测试全部通过

## [1.2.85] - 2026-12-21

### 🛡️ 热退租并发收尾与失败回退加固
- `pending_adopts` 覆盖 adopt、安装租约直到 placement 真正拿到名额的全过程，阻止 tick 在 adopt 成功与名额登记之间的窗口把新租约按 warm 退租释放
- `loaded_hot` 上仍有租约时只对带 `release_retry_at` 的遗留退租做串行重试（持卡锁），绝不误释放新 placement adopt 的租约；释放成功清重试标记
- 热复用激活的健康检查与 watchdog 存活检查改为 3 次短重试，避免单次瞬时失败误判不健康而冷加载/清理
- 热复用不健康路径卸载成功后回退 `idle` 而不是 `loaded_hot`，防止卸载失败/未完成时心跳虚假报告显存仍在；`_container_running` 在 `CancelledError` 时也回收 docker 子进程
- `CardCleaner` 释放域改用 `settings.domain`（默认 OCR），避免与非 OCR 部署配置不一致
- 安全审查修复：placement 准入与 `pending_adopts` 登记改在同一调度锁内原子完成（消除与热退租释放的 TOCTOU）；adopt 返回及等待循环内复查 `lease_lost_pending`，期间进入租约丢失挂起则拒绝接入并归还新 adopt 租约；`_release_lease_keep_model` 增加 `placement_refs/reserved_by` 守卫；各卸载/退租/换新租约路径清理失效的 `lease_lost_pending`
- 测试：补 loaded_hot 新租约不被 tick 释放、pending_adopt 阻止 warm 退租、热复用清理目标 GPU 外部进程、adopt 竞态租约丢失、placement_refs/reservation 阻止热退租等用例；全量 251 passed

## [1.2.84] - 2026-12-21

### 🛡️ 热退租审查修复（并发/隔离/失败关闭）
- 修复 `_release_lease_keep_model` 与同域新 placement adopt 的竞态：释放租约期间标记 `warm_releasing`，新 placement 最多等待 5s（超时 503 not_admitted），避免新旧租约互相误释放/503
- 同域热复用增加外部残留进程校验：`cleaner.gpu_processes(gpu)` 发现非自有进程超阈值时先对目标卡清理（`cleaner.clean(gpu)`，只影响该 GPU），清理失败走完整卸载再冷加载；健康检查加一次瞬时重试，避免单次抖动销毁热缓存
- 不健康 warm 清理失败不再释放租约：改走 `_fail_activation` 保留租约并置 error 重试清理，防止 GPU 占着却谎报可用
- 租约丢失但卡仍在工作：新增 `lease_lost_pending`，拒绝新 placement、心跳 `available=false`、停止续租；工作结束后自动清理并回 idle，避免用失效租约继续接单
- `loaded_hot` 存活看门狗在被新租约接管时不卸载（`_unload_model_only` 要求 loaded_hot 无租约）；`_container_running` 超时/异常回收子进程；`/control/unload` body 限 4KiB
- 测试：补热退租/忙碌卡保护/租约丢失挂起/cleaner 目标卡 payload 等用例，全量 246 passed

## [1.2.83] - 2026-12-21

### ✨ Aster 0.40.30 GPU 热退租（只退租保留显存 + 同域复用 + 按 GPU 清理）
- 复用现有 `loaded_hot` 路径实现 §21 热退租：`AUTO_UNLOAD=0` + `AUTO_RELEASE_LEASE=1` + `LEASE_RELEASE_GRACE_S=15` 时，空闲 15s 仅 `lease/release`、保留容器/模型/显存，心跳 `loaded=true/active/queue=0`，任务索引/只读接口保留；回滚设 `AUTO_UNLOAD=1` 即恢复 15s 停容器退租
- 同域热复用：`_activate_card(hot=True)` 先校验控制面 `ok/model_loaded/state=loaded`，健康时跳过 `CardCleaner`、`docker start`、`/control/load`，直接绑定新 adopt 租约（容器 PID/启动时间不变，无重载）；不健康先完整卸载/停容器/核验显存再冷加载
- `/control/unload` 支持可选 `{"gpus":[0]}` 按 GPU 作用域卸载（`{}` 保持全局），只停目标卡容器，兼容 `loaded_hot` 无租约卡；未知/非法 gpu 400
- warm 存活看门狗：`loaded_hot` 每 5s 检查控制面健康，发现容器被外部停/模型丢失则完整清理回 idle，避免心跳虚报 `loaded=true`；控制器启动时控制面不可达但容器仍在跑也置 error 清理
- `CardCleaner` 图像释放请求改为 `{"gpus":[gpu],"domain":"OCR"}`，避免影响其它 GPU 上的图像/文本热缓存
- 明确保护正在工作的卡：`/control/unload` 遇到活跃任务/在途请求/在途读/待推送结果返回 409 且不卸载；租约丢失时若卡仍忙碌也不卸载显存/退租（标记 `lease_lost_busy`，工作结束后的 tick 再处理）
- 测试：新增热退租/热复用/不健康冷加载/按 GPU unload/liveness/忙碌卡保护用例，全量通过

## [1.2.82] - 2026-12-20

### 🐛 示例脚本发布阶段 fsync 修复
- 修复 `examples/mineru_api_example.sh` 在文件已关闭后调用 `fsync` 导致失败退出；改为关闭前 `flush + fsync`，端到端验证输出 0600、ZIP 4 条目（md + source）

## [1.2.81] - 2026-12-20

### 🛡️ 示例脚本下载/发布竞态加固
- `examples/mineru_api_example.sh`：下载先写入 0700 私有临时目录并校验非符号链接普通文件；发布目标使用 `O_CREAT|O_EXCL|O_NOFOLLOW` 原子创建（已存在/符号链接直接失败退出），不再用 `mv -n` 静默成功；输出已存在时在发起上传前即拒绝

## [1.2.80] - 2026-12-20

### 🛡️ 外部调用示例脚本安全加固
- `examples/mineru_api_example.sh`：移除 `eval` 与 cwd 导入风险（`python3 -I` 显式取字段）；API Key 写入 0600 临时 curl 配置文件，不再出现在进程 argv；下载写临时文件并拒绝覆盖已存在/符号链接目标；明文 HTTP 8088 输出警告并支持 `MINERU_API_BASE`/`MINERU_CA_CERT` 切 HTTPS

## [1.2.79] - 2026-12-20

### 📚 外部 API 说明改版（8088 入口 + Aster API Key + WebUI 管理结果）
- `docs/API调用说明.md` 更名为 `docs/MinerU API调用说明.md`，按 Aster 中心 `/ocr/mineru/*` 对外契约重写（8088 HTTP 外部入口/8443 HTTPS 说明、Aster API Key `X-Api-Key`、全局 `obj_...` 对象、已登记/未登记路由、下载与源文件获取、错误与并发说明）
- 新增 `examples/mineru_api_example.sh`：读取 `MINERU_API_KEY`/`MINERU_API_KEY_FILE`，经 8088 完成上传→轮询→下载 ZIP，不含任何明文密钥
- 文档补充 08 WebUI（http://192.168.0.8:5560/）可查看/预览/下载/删除外部 API 与页面任务的源文件和结果；说明控制器推送与外部 Key owner 隔离关系
- 更新 README/CLAUDE 文档引用

## [1.2.78] - 2026-12-20

### 🐛 控制器根路径本地返回，避免 /ocr/mineru/ 空闲时 502
- 中心 `/ocr/mineru/` 路由映射到节点 `/`；控制器改为本地返回 200 JSON 服务信息（不依赖引擎容器运行），健康检查仍走 `/ocr/mineru/health`，任务接口走 `/ocr/mineru/api/*`

## [1.2.77] - 2026-12-20

### 🛡️ 08 ingest 接口鉴权前置到 multipart 解析之前
- 新增 HTTP 中间件：`/internal/ingest/task` 在读取/解析请求体前先校验 `X-Ingest-Token`（未配置 503，缺失/错误 401），防止未鉴权大文件写入临时盘
- 回归测试覆盖空 body 未鉴权 401

## [1.2.76] - 2026-12-20

### ✨ 70/71 源文件与解析结果主动推送 08（08 内部接收接口）
- 08 新增内部接收接口 `POST /internal/ingest/task`（`X-Ingest-Token` 鉴权，未配置 fail-closed）：接收任务元数据 + 结果 ZIP（流式落盘、无大小上限、磁盘余量保护、安全解压且条目必须位于预期结果前缀下）+ 源文件；按任务 ID 幂等写入 08 本地缓存并返回 ACK；已隐藏任务只 ACK 不落盘；控制器推送的 `ingested` 权威数据不参与 TTL/条数自动淘汰（手动删除才清理）
- 08 列表/详情/预览/源 PDF/下载统一支持 ingested 任务：upload 全局对象任务、同步 `/file_parse` 任务（本地 UUID 键）均可在 08 展示；meta-only 失败任务也可展示
- 70/71 控制器新增推送循环：任务进入 completed/failed 后自动把元数据 + 结果 ZIP（结果目录范围）+ 源文件推送到 08（`MINERU_CTRL_INGEST_URL`/`MINERU_CTRL_INGEST_TOKEN`）；失败指数退避重试；推送状态持久化到宿主机状态文件（重启续推，可直接从宿主机输出目录构造，无需容器在线）；控制器启动时扫描未推送的终态记录补推
- 停容器门控：存在待推送/推送中的任务时禁止空闲卸载/退租，收到 08 ACK 后从确认时刻重新开始 15s 空闲计时
- 全量测试 235 passed

## [1.2.75] - 2026-12-19

### 🔒 控制器持久化状态文件权限收紧
- `MINERU_CTRL_STATE_FILE` 任务/对象索引原子写入时设置 0600，重启恢复保持可用

## [1.2.74] - 2026-12-19

### ✨ 停容器/重启后只读查询与 object_id 契约兼容
- 控制器新增宿主机持久化状态 `MINERU_CTRL_STATE_FILE`（默认 `/var/lib/mineru-controller/state.json`）：任务元数据（filename/size/status/result_path/gpu）与 task/zip/output 对象映射原子落盘，控制器重启自动恢复；`cards.json` 新增 `host_output_dir` 指定宿主机输出挂载目录
- 容器空闲停止或转发 5xx 时，控制器直接从宿主机状态与输出目录提供只读：`GET /api/task/{id}`（含 `_center` 对象映射）、`GET /api/download_zip`（按 task_id 或中心改写后的 `object_id=<local_id>`，流式临时 ZIP，仅打包该任务顶层目录）、`GET /output/raw/<top>/...`（严格路径/符号链接校验）
- 兼容中心契约 `object_id=<local_id>` 查询：重启后仍能从持久化 zip/task 映射解析并改写为 `task_id=<local_id>` 转发或本地只读返回
- 安全加固：只读续命预算与在途阻塞均以真实工作基准 `read_base_active + read_touch_max_s` 为绝对上限（新读 burst 不能重启额度；无基准不续命）；工作请求 acquire/release 只刷新空闲计时不重置基准；仅 POST 进入工作路径（GET 探测不触发租约/加载）；无基准时不使用可变 `last_active` 作为上限
- 测试覆盖持久化重启恢复、停容器只读详情/ZIP/output 与只读预算上限，全量 233 passed

## [1.2.73] - 2026-12-19

### 🛡️ 只读续命限定任务作用域路由
- 仅 `/api/task/...`、`/download_progress/...`、`/api/download_zip`（带对象/任务定位）、`/output/raw/...`（输出对象映射到同一任务）且确属当前卡的任务读 2xx 才刷新空闲计时；query 注入 `task_id` 的任意路径不再续命
- 新增回归测试

## [1.2.72] - 2026-12-19

### 🛡️ 只读活跃延长空闲计时设上限
- 控制器记录 `read_base_active`（最近真实工作/队列活跃时间）；只读请求完成最多把 `last_active` 推到 `read_base_active + MINERU_CTRL_READ_TOUCH_MAX_S`（默认 120s），连续/顺序只读不能无限推迟空闲卸载
- 真实工作/入队/加载/租约分配/释放请求会重置基准；`read_hold_max_s` 仍限制单次在途读阻塞卸载的时长

## [1.2.71] - 2026-12-19

### 🛡️ 只读续命收窄到真实任务读 2xx
- 仅当任务明确归属当前卡且返回 2xx 时才刷新 `last_active`；3xx/4xx/5xx、通用只读探测与未知任务回退探测均不延长空闲计时

## [1.2.70] - 2026-12-19

### 🐛 只读探测失败不再刷新空闲计时
- 控制器 `begin_read` 不再直接刷新 `last_active`；只有转发成功（HTTP < 400）的读请求结束时才刷新，失败/404 探测不续命
- 修复未知任务/已停卡探测循环导致 GPU 容器空闲后仍无法卸载退租的问题

## [1.2.69] - 2026-12-19

### 🛡️ 中心模式安全加固（审查修复）
- 控制器 `/api/download_zip?object_id=...` 必须先解析为本地任务并改写为 `task_id=<local_id>` 再转发；未知/冲突对象定位直接 400，避免引擎忽略 `object_id` 触发无参全量打包
- 引擎 `/api/download_zip` fail-closed：缺少 `task_id`/`files` 返回 400；传 `object_id` 返回 400（必须用 `task_id`）
- 08 解压校验 ZIP 条目必须位于任务预期结果前缀下，拒绝混入其它任务/目录（防跨任务结果泄漏），并清理已污染缓存
- 控制器/旧 router 转发剥离 `Authorization`、`X-Api-Key`、Cookie、apikey 等用户凭据，不向卡内引擎透传
- 08 中心按需缓存：锁按目标在无等待者时回收、未知对象负缓存限流、列表详情补全限流（`MINERU_UI_CENTER_LIST_DETAIL_MAX` 默认 50）、已隐藏任务拒绝缓存与所有读取接口（缓存提交时二次校验 DISMISSED）
- 控制器只读在途计数最长推迟卸载 `MINERU_CTRL_READ_HOLD_MAX_S`（默认 300s），避免无限占卡；通用只读探测同样计入 read_refs
- 测试覆盖安全回归；全量 229 passed

## [1.2.68] - 2026-12-19

### ✨ 中心按卡分发落地准备：控制器详情对象映射 + 08 中心模式
- 50 旧 `mineru-router` 停止并 disable，任务入口切换为 Aster `/ocr/mineru/*` 按卡轮转 placement
- 控制器：中心模式任务详情注入 `_center`（task/zip/output 对象映射与中心 URL）；兼容 `/api/download_zip?object_id=<local_id>` 与 `/output/raw/<top>/...` 对象重写路径；只读请求在途计数 `read_refs` 期间不触发空闲卸载/退租，避免大文件传输中被停容器
- 08：新增 `MINERU_UI_CENTER_MODE`：分页读中心 `/api/tasks`，`X-Api-Key` 注入（单 `mineru-ui-08` Key，不做用户隔离，禁重定向）；详情/结果按全局对象定位；ZIP 用 `object_id` 流式下载并缓存；08 自上传任务与外部任务统一缓存；markdown/asset/源 PDF/下载优先本地缓存并按需回填；下载/批量下载流式临时 ZIP；中心模式跳过未登记 `/api/queue/*`、`/api/retention`
- 文档：`docs/center-placement-adaptation.md` 更新；共享文档追加 §17 MinerU 切换申请（BFF OCR skip、71 concurrency=2、nginx 收口、对象/路由确认、验收/回滚）

## [1.2.67] - 2026-12-19

### 🛡️ 映射淘汰/终态上报/流总时限/清理幂等加固
- 任务对象映射淘汰仅限“已上报终态且当前无任何卡活动任务引用”的条目，活跃/未上报任务不淘汰
- 任务消失判定按 `task_last_seen` 追踪，要求其它卡也无活动引用且不覆盖已有终态待上报状态
- 请求体流新增独立总时限 `MINERU_CTRL_BODY_TOTAL_TIMEOUT_S`（默认 600s，下限 60s），与空闲超时共同防 slowloris
- 流式响应 cleanup 改为共享 cleanup task + `asyncio.shield`：成功后才标记完成，取消/失败可重试且不重复执行

## [1.2.66] - 2026-12-19

### 🛡️ 中心对象归属与映射清理加固
- 引擎 `/api/upload_with_progress`：未完成任务复用严格按 `X-Mineru-Placement-Id` 归属（仅同 placement 可复用，旧模式/不同 placement 一律新建任务），控制器仅对中心 placement 请求注入内部归属头
- 控制器 `register_placement_objects`：同一 task 已被其它 placement 注册时拒绝（`object_ownership_conflict`），不覆盖原归属；注册序列化防并发覆盖
- 输出对象登记校验任务原始 placement 归属；`_forget_task_objects` 同步清理 `_task_output_top`/`output_objects`/`_output_object_urls`/`_output_reg_seen`/待登记队列（多任务共享 top 时保留仍被引用的映射）
- 测试同步

## [1.2.65] - 2026-12-19

### 🛡️ yield 生命周期/竞态与租约释放 TOCTOU 修复
- yield 绑定具体租约（lease_id/epoch 或 group_id+gpus），`_tick_card`/准入前自动清理失效 yield，避免 lease 已释放后永久拒单死锁；心跳 `available=false` 反映 yield 中
- adopt 返回后在锁内再次检查 yield（期间命中则拒绝并归还未安装的新租约，按已 adopt 返回 503 yielding 而非 not_admitted）；等待循环分配/激活前再次检查
- `_release_if_unused` 不再先清 `card.lease`：先置 unloading 阻止准入，shield 执行 release 成功后才清 lease；失败恢复 lease 走 tick 退避重试，取消也会等待释放完成后正确恢复

## [1.2.64] - 2026-12-19

### 🛡️ 控制器流式代理慢流/清理/对象映射加固
- `/api/queue/start` 请求体在拿卡前读取（带超时 408），避免占用卡名额；所有已拿卡分支保证 finally 释放 inflight/placement_ref
- 请求体流转发增加空闲超时 `MINERU_CTRL_BODY_IDLE_TIMEOUT_S`（默认 60s）与总时限（forward_timeout_s），慢客户端超时/断连时释放卡与租约引用
- `/file_parse` 流式响应 cleanup 幂等化并挂 `BackgroundTask` + `try/except BaseException`，流未消费/取消/构造异常也关闭上游并释放名额
- 对象映射有界：object_id→task 反向索引消除全表扫描；终态/过期任务上报 failed 后清理映射，超过 5000 条淘汰非待上报旧映射
- 测试全量通过

## [1.2.63] - 2026-12-19

### ✨ 中心对象补全：zip 对象 + 完成后 output 对象
- 中心模式 `/api/upload_with_progress` 返回前同时注册 `kind=task` 与 `kind=zip`（`local_path=/api/download_zip?task_id=<local_id>`），响应附 `zip_ids`/`zip_urls`
- 任务完成轮询到 `result_path` 后，用原 placement_id 注册 `kind=output`（`local_id=<输出顶层目录>`，`local_path=/output/raw/<top>`，覆盖结果文件与 `source/` 源 PDF），映射保存在控制器内供后续使用；超过 placement 600s 宽限注册失败按失败处理不阻断任务上报
- 测试覆盖任务/zip/output 注册、状态上报；全量测试通过

## [1.2.62] - 2026-12-19

### 🛡️ placement 租约状态/泄漏/yield_leases 加固
- adopt 后租约只安装一次；若等待期间被并发 fail/tick 清理或替换，请求以 `lease_lost` 503 中止，不再用旧租约重新激活
- adopt 返回与本地既有租约不同（lease_mismatch）时不覆盖，尽力归还新 adopt 租约并返回 503；激活阶段租约冲突也归还新租约
- 请求等待/激活异常/取消且尚未分配名额时，若租约仍为本次安装且无引用/无任务/空闲则立即归还，避免租约泄漏
- 心跳响应 `yield_leases` 不再静默忽略：匹配本节点租约后置 `yield_requested`，拒绝该卡新 placement（503 not_admitted yielding），在途/引用归零后立即卸载/停容器/退租（当前 71 GPU0 高优先级规则下通常为空，仅作兼容）

## [1.2.61] - 2026-12-19

### ✨ 流式转发与中心对象注册（placement 模式第二/三阶段）
- 控制器代理：`/api/upload_with_progress` 请求体 `request.stream()` 流式转发、响应小 JSON；`/file_parse` 请求与 ZIP 响应均流式（StreamingResponse），流结束/异常时释放 inflight/placement_ref；`/api/queue/start` 保持小体
- 中心模式 upload 响应：engine 返回本地 task_ids 后，控制器通过 `POST /api/cluster/objects/register` 注册 `kind=task`（local_path=/api/task/<id>, status=queued），返回前将 `task_ids` 替换为全局 `obj_...` 并附 `object_ids`/`urls`；注册失败返回 503 且不返回本地 ID
- 任务状态上报：轮询到已注册任务状态变化时进入待上报队列，`_report_loop` 批量调用 `POST /api/cluster/objects/report`
- 引擎 `/api/upload_with_progress`、`/file_parse` 上传改分块流式落盘（不再 `file.read()` 整包进内存）；08 `/api/upload` 与 `_submit_one` 改流式写盘/流式 multipart 提交（UI 版本 1.0.54）
- 新增 Flow 测试（注册/ID 替换/头剥离/共享租约），全量测试通过

## [1.2.60] - 2026-12-19

### ✨ MinerU 控制器接入 Aster 中心 placement/adopt（默认关闭，待维护窗口切换）
- 新增 `multicard/placement.py`：与中心一致的 `grp-...` 组 ID 算法（OCR GPU0=`grp-791...`、GPU1=`grp-1cb...`）、受信 `X-Aster-*` 头严格解析/校验（placement/request/attempt id、model/group/gpus/workers/mem 必须与本地卡配置一致，否则 `not_admitted` 400/429/503）
- `LeaseClient` 新增 `adopt()`（HTTPS 直连中心 `/api/cluster/lease/adopt`，校验响应 shape；`expires_at=0` 视为不过期）与 `heartbeat()`（POST `/api/cluster/lease/heartbeat`，节点一次带本节点全部卡 `models[]`：`grp-...`、`running/queued/oldest_wait_s`、`workers`、`available`、`loaded`、`actual_gpus` 物理 GPU、`placement_adopt=1/center_placement=1`；安全忽略 `yield_leases`）
- 中心模式（`MINERU_CTRL_CENTER_PLACEMENT=1`）工作请求走 placement：adopt→同卡共享租约/epoch 引用计数→在指定卡加载/排队；`placement_refs` 计入空闲/卸载 gating、`unload_all` 忙检查；不再调用旧 `lease/acquire`；整组 release 保持不带 gpus；转发到卡容器时剥离 `X-Aster-*`/`X-Agent-Token` 等受信头
- 默认 `MINERU_CTRL_CENTER_PLACEMENT=0` 保持旧 `/mineru/` 模式运行，不影响当前生产；切换前仍需中心 `workers_map` 改 2、BFF 设置 `IMAGEHUB_NODE_OBSERVE_SKIP_DOMAINS=OCR`，以及后续网关流式化/对象注册/report 改造

## [1.2.59] - 2026-12-19

### 🛡️ 50 router slowloris 绝对截止时间与并发拒绝
- 请求头/请求体阶段使用绝对截止时间看门狗：到点 `shutdown(SHUT_RDWR)` 强制打断阻塞中的 read/readline，不再只依赖逐次 socket timeout（慢滴流无法把总时限无限延长）
- 请求体改为 `read1` 小块读取并逐块检查 deadline，chunked 分块行/trailer/CRLF 同样受绝对时限约束
- 并发上限满时立即返回 503 并关闭连接，不再阻塞 accept 循环影响其他连接
- 仍默认不限制文件大小（仅受总时限与磁盘余量保护，参数均可配）

## [1.2.58] - 2026-12-19

### 🛡️ 50 router 并发磁盘预留与 slowloris 防护
- 暂存磁盘额度改为全局共享预留 `_DiskReserver`：每块写入前按 `磁盘可用 - min_free - 其他请求已预留` 原子预留，避免多并发 TOCTOU 写满磁盘；关闭/失败时释放
- 请求体读取增加总时限 `MINERU_ROUTER_BODY_TOTAL_TIMEOUT_S`（默认 3600s）+ 分块空闲超时（默认 300s），每次读取按剩余总时限收缩 socket timeout，防 slowloris
- 请求行/头部读取超时 `MINERU_ROUTER_HEADER_TIMEOUT_S`（默认 30s）；并发处理线程上限 `MINERU_ROUTER_MAX_CONCURRENT`（默认 128），超限阻塞 accept 不无限建线程
- 仍默认不限制请求体大小（413 仅当运维显式设置 `MINERU_ROUTER_MAX_BODY_BYTES>0`）

## [1.2.57] - 2026-12-19

### 🛡️ 50 router 落盘暂存资源保护
- 请求体暂存（默认超 8MiB 落盘）新增磁盘余量保护 `MINERU_ROUTER_MIN_FREE_BYTES`（默认 1GiB），每 16MiB 检查一次，不足返回 507，不写满磁盘；仍默认不限制文件大小
- 请求体读取设置分块空闲超时 `MINERU_ROUTER_BODY_TIMEOUT_S`（默认 300s），超时返回 408；失败/异常立即关闭并清理暂存文件
- 维护接口令牌校验提前到读取请求体之前，未授权请求不再触发落盘
- 可配置 `MINERU_ROUTER_SPOOL_DIR`；`MINERU_ROUTER_MAX_BODY_BYTES>0` 时仍可选启用硬上限（默认 0 不限制）

## [1.2.56] - 2026-12-19

### 🛡️ 大文件无上限下的内存/磁盘保护
- 50 router 请求体改为分块读取并落盘暂存（`SpooledTemporaryFile`，超过 8MiB 自动转临时文件），不设大小上限但不再把大文件整体堆在内存；请求结束关闭清理
- 08 外部结果缓存：ZIP 下载与解压改为按**实际写入字节**计量（不信任 `info.file_size`），每 16MiB 检查磁盘余量，保留 `MINERU_UI_EXTERNAL_MIN_FREE_BYTES`（默认 1GiB），防止 zip 炸弹/磁盘写满；仍保持默认不设文件大小上限
- UI 版本 1.0.53；测试同步

## [1.2.55] - 2026-12-19

### ✨ 去掉 MinerU 侧文件大小上限（支持大文件）
- 50 router `MINERU_ROUTER_MAX_BODY_BYTES` 默认改为 `0`（不限制请求体大小）；nginx `/mineru/` `client_max_body_size 0`（不限制上传）
- 08 外部结果缓存默认不限制 ZIP 大小（`MINERU_UI_EXTERNAL_ZIP_MAX_BYTES=0`），改为流式下载到临时文件后解压，避免大结果占用内存；仍可通过环境变量配置上限
- 文档补充：要求 Aster/Agent 链路取消 64MiB 请求、512MiB 响应限制并确认大文件/长任务超时

## [1.2.54] - 2026-12-19

### 🛡️ 安全审查修复：符号链接包含与控制器 inflight 状态
- 08 `_source_file_in_root` 解析目录/文件真实路径并强制包含在任务缓存目录内；`_extract_zip_safely` 拒绝 ZIP 中符号链接条目
- `persist_task_source` 校验 `result_dir/source` 及目标文件非符号链接并强制包含；写内容使用 `O_NOFOLLOW`
- 控制器 `/health` 暴露每卡 `inflight` 与顶层 `inflight_total`；`serving` 计入尚未映射到任务状态的 inflight 请求，`state` 在存在 inflight 时不会误报 idle（/file_parse 排队/处理仍准确显示 running=2/queued=2）
- UI 版本 1.0.51；测试同步

## [1.2.53] - 2026-12-19

### ✨ 每卡统一队列（2 运行、其余等待）+ API 源 PDF 存到 08
- 引擎每卡（每容器）合并 UI/API 槽位为单一 `card_slots=Semaphore(2)`：UI 上传、`/api/upload_with_progress`、`/file_parse` 统一共用，最多 2 个解析并发，其余排队等待；不再出现 UI+API 4 并发
- `/file_parse` 任务先登记为 `queued`（“等待GPU槽位”，有 `queue_position`），拿到槽位才转 `processing`；`direct` 任务不会被 upload worker 误取；worker 无队列任务时不再空占槽位
- 控制器 `PER_CARD_CAPACITY` 默认改为 2；健康/状态新增每卡 `running_tasks`（执行中=processing）与 `queued_tasks`（等待=pending/queued），`serving` 为实际执行数、`waiting` 含排队任务；队列未清空时 `busy>0` 不会触发空闲停容器
- 源 PDF 到 08：
  - 引擎 `/file_parse` 成功结果与队列任务解析结果均在结果目录下保存 `source/<文件名>`（含上传原文件），随结果 ZIP 下载
  - 08 外部结果缓存解压后自动包含源文件，元数据标记 `source_available=true`；`/api/task/{id}/source` 从本地缓存提供 PDF；前端外部缓存任务左栏正常加载源 PDF
- 文档与测试同步（196 tests）；UI 版本 1.0.50、静态资源 v=1028

## [1.2.52] - 2026-12-19

### 🛡️ 外部任务缓存与保留策略安全加固
- 08 `POST /api/download` 对非本地任务 id 强制 `EXTERNAL_ID_RE` 校验，非法 id 返回 400；上游 task_id 统一严格 URL 编码
- 外部结果 ZIP 改为流式下载并硬限制大小；缓存失败按 (task_id,result_path) 指数退避（上限 300s），避免失败任务每 3 秒重试风暴
- 外部结果缓存增加 TTL（`MINERU_UI_EXTERNAL_CACHE_TTL_DAYS`，默认 30 天）与数量上限双重淘汰，后台清理循环同步清理目录
- 引擎保留策略修正：`file_parse_*` 结果目录与普通结果同等受 `output_days`/`output_max_gb` 约束，配额按“保留最新、淘汰最旧”；活跃任务关联目录受保护
- 文档/测试同步；UI 版本 1.0.49

## [1.2.51] - 2026-12-19

### ✨ 外部 API 任务解析结果缓存到 08 工作台（持久可看）
- 引擎 `/file_parse` 成功解析后保留结果目录并写入 `TaskInfo.result_path`（失败/拒绝请求仍立即清理；过期目录由生命周期清理回收）；`/api/download_zip?task_id=` 支持按 `TaskInfo.result_path` 定位结果目录
- 08 工作台后台每约 3 秒同步外部 API 已完成任务：下载结果 ZIP 并安全解压（禁止路径穿越/软链、1GB 上限）到 `/app/data/external_results/<task_id>/`，元数据持久化到 `/app/data/external_tasks.json`
- 外部任务列表 / 状态 / 右侧 Markdown·structured_content·图片 / ZIP 下载均优先走本地缓存：引擎容器空闲 15 秒停止后任务仍留在 08 列表并可查看，不再因容器停止消失
- 删除/清除外部任务时同步清理 08 本地缓存副本；批量打包下载支持外部缓存任务
- 前端提示更新：外部缓存任务显示“解析结果已缓存到 08，可在右侧查看”；静态资源 v=1027，UI 版本 1.0.48
- 说明：外部 API 调用未把源 PDF 落盘到 08，左栏仍无本地源文件；解析结果（Markdown/结构化/图片/ZIP）已存 08

## [1.2.50] - 2026-12-19

### 🛡️ 显存确认加固：无法归属的 GPU 进程按未确认处理
- `_confirm_vram_released` 改为 fail-closed：`nvidia-smi` 行中 PID 非数字/缺失或 `/proc/<pid>/cgroup` 不可读时返回未确认，不再跳过该进程
- 未确认继续保留租约、error 退避重试，直到全部进程可归属或已退出后才退租
- 说明：控制器以 host 运行 `nvidia-smi`（host PID 命名空间），结合 `docker inspect State.Running=false` 双重确认；188 tests

## [1.2.49] - 2026-12-19

### 🛡️ 退租前显式确认显存已全部释放
- `docker stop` 卡容器后增加显存确认：`docker inspect State.Running=false` 且 `nvidia-smi --query-compute-apps` 中没有属于该容器 cgroup 的进程；查询失败/仍有进程视为未确认（fail-closed），不释放租约
- 未确认时卡进入 `error` 保留租约退避重试，确认显存释放成功后再释放租约回到 `idle`
- 实测经 50 路由 6 并发 `/file_parse`：全部 200（71 3 个、70 GPU0 2 个、70 GPU1 1 个），5 个小任务 39.6–49.7s，溢出到 70 GPU1 的 1 个 138.7s；三卡分别在空闲 15 秒后卸载→停容器→退租，结束后三容器 Exited、租约全空、显存回落至 0（71 GPU0 1MiB，70 GPU0 7MiB/GPU1 1MiB）
- 文档同步；188 tests

## [1.2.48] - 2026-12-19

### 🔧 全释放方式修正为 docker stop / docker start
- 实测确认容器主进程启动即占约 256MiB CUDA 上下文，`docker restart` 无法降到 0；改为空闲 15 秒卸载后 `docker stop -t 10 -- <container>`，进程退出后该容器全部显存释放，再退租
- 下次接活时先 `docker start -- <container>` 并轮询 `/control/health` 就绪（ok=true、model_loaded=false、state=unloaded），再 `/control/load`
- 卸载失败兜底：`FULL_VRAM_RELEASE=1` 直接 stop 容器；`=0` 才走 restart 兜底
- 文档/示例同步更新；全量 185 tests

## [1.2.47] - 2026-12-19

### ✨ 空闲 15 秒后全部释放显存并退租（按 GPU 组独立）
- 策略改为：每张卡（GPU 组）任务结束后保持 ready + 租约 15 秒；期间来新任务直接复用已加载模型
- 满 15 秒空闲：先 `/control/unload` 卸载模型，再 `docker stop` 该卡容器（进程退出，主进程约 256MiB CUDA 上下文一并释放，显存彻底全释放），最后才向中心释放该 GPU 组租约
- 下次接活先 `docker start` 该卡容器并等待控制面就绪再 `/control/load`；卸载/停止失败保留租约并进入 error 退避重试，确认显存全部释放前不退租
- 按卡独立计时：70 上 GPU0 空闲 15 秒释放不影响仍在工作的 GPU1；71 与 70 控制器各自独立
- `AUTO_UNLOAD` 默认改为 1；`AUTO_RELEASE_LEASE`（退租保模型 loaded_hot）仅在 `AUTO_UNLOAD=0` 时生效，避免 0 秒提前退租
- 新增 `MINERU_CTRL_FULL_VRAM_RELEASE`（默认 1）与 `MINERU_CTRL_FULL_RELEASE_TIMEOUT_S`（默认 120）
- 注意：容器停止会丢失该卡内存任务列表（结果文件保留在输出目录），下次任务需容器启动 + 冷加载；未配置 `container` 的卡只能控制面卸载（残留约 256MiB）

## [1.2.46] - 2026-12-19

### 🛡️ /file_parse 任务登记安全加固
- 进度回调仅在任务仍为 PROCESSING 时更新，解析完成后的迟到回调不会回写状态
- 3.x 兼容解析路径用 try/finally 回收进度模拟任务，异常时不再泄漏后台任务
- 引擎容器与 create-containers 默认镜像更新为 `mineru-web:1.2.46`（71/70 已切换）
- 说明：/file_parse 任务登记按需求用于 08 工作台汇总展示 70/71 的 API 请求；任务列表沿用既有内部工作台权限模型（不新增鉴权）

## [1.2.45] - 2026-12-19

### 🔧 部署脚本同步
- `multicard/deploy/create-containers.sh` 默认镜像更新为 `mineru-web:1.2.44`（含 `/file_parse` 任务登记）；71/70 引擎容器已切换到该镜像

## [1.2.44] - 2026-12-19

### ✨ API 直接调用（/file_parse）任务也进入任务列表
- 引擎 `/file_parse` 为每个上传文件登记 `TaskInfo`（origin=api、真实文件名/大小）：解析中显示进度，成功标记完成（消息说明结果已由 API 同步返回、不落盘保留），失败标记失败；异常/降级分支统一收敛为失败
- 08 工作台（UI 1.0.47）对“已完成但无 result_path”的 API 任务直接显示提示，不再尝试加载不存在的预览；静态资源 v=1026
- 安全加固：外部任务隐藏列表上限 5000，防止 dismissed.json 无限增长
- 说明：/file_parse 保持原有同步返回 ZIP/JSON 且请求结束回收临时目录的语义，仅新增任务列表可见性

## [1.2.43] - 2026-12-19

### ✨ 文件管理抽屉批量操作 + 任务队列打包下载
- 文件管理每行固定展示复选框（`.file-check` 不收缩），与全选/已选计数联动
- 文件管理工具栏新增「删除选择」「全部清除」按钮：批量调用 `DELETE /api/task/{id}`，从本界面移除记录（不删引擎侧解析结果），并同步清理选中态与预览
- 任务队列工具栏新增「打包下载」图标按钮：对勾选的已完成任务调用 `/api/download?task_ids=...` 一次打包下载
- 修复上一版部署后旧页面仍显示无复选框的问题：静态资源版本递增到 v=1025，UI 版本 1.0.46

## [1.2.42] - 2026-12-19

### 🐛 修复 08 工作台“清空全部任务”无效果
- 原因：08 工作台会把 50 路由返回、不在本地 tasks.json 中的任务标为 `external`（API 创建）并只读，前端“删除/全选/清空”直接过滤掉它们；当前 31 个任务全是 external，点击清空直接返回、无任何变化
- 后端（mineru_ui）：新增持久化隐藏列表 `data/dismissed.json`；`DELETE /api/task/{id}` 对外部任务记录隐藏并持久化（不删引擎侧解析结果），`/api/tasks` 过滤隐藏项
- 同时修复：删除本地任务或本机清理删掉本地记录后，引擎侧同一任务会以 external 身份重新出现；现在会同步隐藏对应 `upstream_id`
- 前端：外部任务也显示勾选/删除按钮并纳入全选与清空；确认文案改为“仅从本界面移除记录，不删除引擎侧解析结果”；静态资源缓存版本递增；UI 版本 1.0.45
- 测试：tests/test_mineru_ui.py 新增删除外部任务/本地删除隐藏 upstream/列表过滤用例

## [1.2.41] - 2026-12-17

### 🛡️ 清卡器安全加固 + 多任务实测
- 清卡器正向识别自身进程：只排除 `cards.json.container` 对应的 Docker 容器 cgroup 与控制器自身 PID；不再用命令行子串猜测；无容器身份时 fail-closed 不排除任何进程
- `_force_reclaim` 遇到受保护 systemd 单元/容器（docker/containerd/ssh/mineru/imagehub 等）直接跳过，绝不 fall through 到 kill；普通服务先 `systemctl stop`、普通容器先 `docker stop`，仍存活才 SIGTERM/SIGKILL
- 进程身份使用 `/proc/<pid>/stat` starttime；每次 stop/kill 前复核，kill 优先 `pidfd_open + pidfd_send_signal`，防止 PID 复用误杀
- `MINERU_CTRL_AUTO_RELEASE_LEASE` 改为显式 opt-in（默认 0；71/70 `/etc/mineru/multicard.env` 显式设为 1，按运维要求“干完活退租保留模型”）
- 多任务实测（10 个任务经 08→50 路由）：71 5 个（01/03/05/07/09）；70 5 个（GPU0：02/04/08，GPU1：06/10）；过程中 GPU0 先完成退租保留模型、70 因并发需求拉起了 GPU1；全部完成后三卡均 `loaded_hot` 且租约为空、中心 `leases=[]`；加固后再测热复用 0.209s 成功

## [1.2.40] - 2026-12-17

### ✨ 干活前清卡（unload→stop→kill）与干完活“退租不卸载”
- 新增 `multicard/cleaner.py`：拿卡租约后、加载/复用模型前检查目标物理卡其它进程显存（排除自身 MinerU 进程，阈值默认 1024MiB）
  - 先调 ImageHub 内部释放接口 `POST /api/internal/image/release` 优雅卸载图像后端（ComfyUI 等）
  - 仍清不掉时先 `systemctl stop` 对应服务 / `docker stop` 对应容器，最后才 SIGTERM/SIGKILL 占用进程
  - 清理失败不加载、释放租约、退避重试
- 控制器默认干完活**退租但保留显存里的模型**（`loaded_hot`）：任务结束 `busy=0` 后 `release` 卡租约（`MINERU_CTRL_AUTO_RELEASE_LEASE=1`），不调 `/control/unload`；下次任务重新申请同组租约后直接复用已加载模型
- `POST /control/unload` 全释放（shutdown EngineCore）并支持 `?force=1`；控制面卸载失败时可按卡容器名 `docker restart` 兜底（`unload_force_fallback` 默认开），保证租约释放前显存已空
- `cards.json` 每卡增加可选 `container` 字段；71/70 已配置（`mineru-web` / `mineru-web-0/1`）
- 70 实测：清卡前 ComfyUI 占 GPU0/1 各约 14.5GB → 调 ImageHub release 后 `comfyui-h3.service` inactive、GPU1 14859→1MiB；加载任务完成后卡为 `loaded_hot`（模型保留 GPU0 5784MiB）、中心租约已释放 `leases=[]`；热复用新任务耗时 0.211s；`POST /control/unload` 3.12s 全释放到 273MiB，任务列表仍保留；169 tests

## [1.2.39] - 2026-12-17

### 🛡️ 安全审核修复：unload 竞态与控制令牌作用域
- `unload_all` 在调度锁内统一校验 `busy/reserved_by/loading/activation_task/waiting`，任一为忙返回 409，不取消在途激活任务；待卸载卡先原子置为 `unloading` 阻止新请求选入，卸载前在卡锁内再次校验，单卡失败继续处理其余卡
- `/control/unload`、`/control/health` 只接受控制器专用令牌 `MINERU_CTRL_TOKEN`；单卡控制令牌不能跨卡触发卸载或读取聚合控制状态（实测单卡令牌 401）
- 实测修复后 `POST /control/unload`：70 从 ready+租约经 2.53s 全释放并退租，71 空闲返回 already；163 tests

## [1.2.38] - 2026-12-17

### ✨ 干完活不自动释放；unload 请求全释放显存
- MinerU 控制后端卸载默认改为 `shutdown`（退出 EngineCore，显存全释放）；`MINERU_CONTROL_UNLOAD_MODE=sleep` 可恢复原 sleep(level=1) 秒级唤醒模式
- 多卡控制器默认不再空闲自动 unload/退租（`MINERU_CTRL_AUTO_UNLOAD=0`）：任务完成后保持模型加载与租约，下一次任务直接复用；配置收缩/停机仍会安全卸载
- 控制器新增显式控制接口：`POST /control/unload`（卸载所有已加载卡、确认显存释放后释放租约；忙时返回 409）、`GET /control/health`（需 `X-Control-Token`，匹配控制器状态令牌或任一卡控制令牌）
- 71 也切换到 70 同款 `mineru-controller.service`（停用 Aster `ocr-gateway.service`），71/70 使用同一镜像 `mineru-web:1.2.38`
- 实测：71/70 冷加载并完成任务后等待 >15s 仍保持 `ready` + 租约（不自动释放，71 GPU 5717 MiB、70 GPU0 含 ComfyUI 20389 MiB）；经 `POST /control/unload`（各约 2.4–3.1s）后 EngineCore 退出、租约释放、中心 `leases=[]`，71 显存 5717→266 MiB、70 仅剩 ComfyUI 与 ~256 MiB 主进程上下文（EngineCore 704MB 及权重全部释放）；全释放后再次任务可正常冷加载（有 torch compile 缓存时约 19s）并回到 ready+租约；控制器忙时 unload 返回 409
- 说明：全释放后主 `gradio_app.py` 进程仍保留约 256 MiB CUDA 上下文（保留任务列表/结果不丢），要彻底 0 MiB 需重启主进程/容器（会丢内存任务列表）

## [1.2.37] - 2026-12-17

### 🐛 修复 70 OCR 域心跳被中心跳过
- 70 多卡控制器 `/health` 补齐中心 OCR 域心跳契约字段：`domain: "OCR"`、`serving`（当前在途/活跃请求数）、`waiting`、`oldest_wait_s`
- 修复前 imagehub 节点观测报 `OCR.serving 不是非负整数` 并跳过 OCR 域；修复后中心 `/api/cluster/status` 同时出现 `srv-d314847b` 与 `srv-70` 的 OCR 心跳（159 tests）

## [1.2.36] - 2026-12-17

### ✨ 08 WebUI 改走 50 中心入口（多服务器任务分发）
- 新增 `mineru_router/`（50 本机 `127.0.0.1:7880`，systemd `mineru-router.service`）：nginx `https://192.168.0.50:8443/mineru/` 反代到该路由
- 任务分发：`/api/upload_with_progress`、`/file_parse` 按 `active + reserved` 选负载最低服务器并预留名额，并发/连续任务会分到 71 和 70 两台
- 任务亲和：记录 `task_id → 服务器`，状态/Markdown/ZIP/输出原始文件按任务回原机；路由重启后逐台探测恢复；`/api/tasks`、`/api/file_list` 聚合两台，队列启停/清理类接口广播
- 维护接口：`/api/retention` 校验 08 的 `X-Maintenance-Token` 后，用 71/70 各自的维护令牌转发；GET 设置取第一台、占用求和，POST/清理广播两台
- 部署：50 nginx 新增 `/mineru/` location（已备份原配置）；08 容器环境 `MINERU_API_URL=https://192.168.0.50:8443/mineru`（镜像仍 `mineru-ui:1.0.44`）
- 实测：经 08 上传 2 个并行任务分别落到 71 与 70 GPU0；中文文件名任务同样分到 71/70；两侧 Markdown、asset(结构化 JSON)、ZIP 下载、PDF 源文件均 200；08 系统设置读写经路由正常；浏览器打开 08 列表 67 个任务、点击 70 上任务可加载 12 页 PDF 与 Markdown，无控制台/HTTP 错误；158 tests

## [1.2.35] - 2026-12-17

### ✨ 70 MinerU 多卡控制器
- 新增 `multicard/` 控制器（70 独立 systemd 服务，对外仍为原 MinerU API `0.0.0.0:5555`）
  - 拉取中心 `GET /api/cluster/config`，读取 `OCR.models.mineru.gpus`（兼容域级 `gpus`），失败保留 last-known-good
  - 每卡单卡租约（`domain=OCR`, `gpus=[gpu]`, `group_id=mineru-gpu-<gpu>`），按需申请/续租/释放
  - 来任务选允许空闲卡 → 租约 → `/control/load`（vLLM sleep/wake）→ 转发；单卡满载且另一张允许卡空闲时可再申请 GPU1 加载
  - 单卡空闲宽限期后 `/control/unload` 再 release 该卡租约，另一张卡不受影响；正常停机/启动时卸载残留模型并释放租约
  - 任务亲和：`task_id → 卡`，状态/Markdown/ZIP/输出文件回原卡；`/api/tasks` 合并两卡；控制器重启后可探测任务所在卡
  - `/health` 精简状态，`/status` 需 `X-Controller-Token`
- 70 部署：从 71 复制 `mineru-web:1.2.31` 镜像，创建 `mineru-web-0`（GPU0，27860/27861）与 `mineru-web-1`（GPU1，27862/27863），常驻容器、独立 output/config 卷；`mineru-controller.service` active
- 验证：单任务只申请 GPU0 → 完成 → 空闲 unload+release；2 个并发任务分到 GPU0/GPU1（独立租约 `mineru-gpu-0/1`）；任务状态/Markdown/ZIP/输出文件经控制器返回正常；全部空闲后中心 `srv-70 leases=[]`、两卡显存回落
- 清理了一条阻塞 GPU0 的遗留 PADDLEOCR 租约（`lease-dac88d26ed89` epoch 37，state=unknown）
- 代码审核修复：租约 expires_at/GPU 严格校验、`LeaseLost` 视为已退租、卸载未确认时保留租约并进入 error 重试、加载失败/取消也做卸载收尾、tick/poll 按卡并行与续租退避、中心配置未成功前 fail-closed、域 `enabled=false` 与配置收缩排空、上游消失任务清理、任务接口按卡亲和/全局接口聚合广播；154 tests

## [1.2.34] - 2026-12-12

### 🛡️ gzip 压缩加上限并移出事件循环
- 超过 `MINERU_UI_GZIP_MAX_BYTES`（默认 4MB）的 JSON/文本不再压缩，避免大响应额外占内存
- 压缩改为 `asyncio.to_thread`，不阻塞事件循环（136 tests；镜像 `mineru-ui:1.0.44`）

## [1.2.33] - 2026-12-12

### 🐛 修复本机清理误删旧记录
- `_prune_local_tasks` 对缺少 `created_at` 的旧任务记录不再当作“很旧”删除，时间未知时保守保留（136 tests；镜像 `mineru-ui:1.0.43`）

## [1.2.32] - 2026-12-12

### ⚡ 08 工作台点开文件提速
- 右栏改为**按页懒渲染**：先建页占位，只为视口附近（±1200px）的页生成块 DOM，页内块不再一次性全量插入；未填充页用估算高度占位
- Markdown/JSON 只渲染当前页签，切换页签时才构建另一侧；跳页时边填边对齐，避免占位高度变化导致落点偏移；页内滚动不再提前误判下一页
- 快速切换任务时，旧任务晚到的状态/PDF/缓存结果不再覆盖当前任务（`S.selected` 校验）
- 08 结果文件加 `Cache-Control: private, immutable`（7 天）、图片 `decoding="async"`；结果目录按任务缓存 10 分钟并对并发 miss 去重，图片不再每张都查一次 71 状态；上游 httpx 连接复用
- JSON/文本类结果在 08 侧按需 gzip（实测结构化结果 1.6MB → 250KB），正确处理 `gzip;q=0`，响应带 `Vary`
- 任务 `lost`/`failed` 时右栏给出明确提示，不再无限停在“加载解析结果…”
- 本地无头浏览器实测：298 页 / 4182 块样例，点击到首块 Markdown 约 **0.20s**，首屏 DOM 仅 14–22 块（此前全量 4182 块）；JSON 页签首块约 0.1s；135 tests；镜像 `mineru-ui:1.0.42`
## [1.2.31] - 2026-12-12

### 🛡️ 修复容量配额可被 /file_parse 绕过
- 未过期 `file_parse_*` 目录仍不参与删除，但其占用现在计入 `kept_bytes`/`usage_bytes` 与配额判断
- 当这些不可删目录挤占额度时，按最旧优先删除其它可删结果目录，保证 `output_max_gb` 真实生效
- 新增稀疏文件回归测试（133 passed）

## [1.2.30] - 2026-12-12

### 🛡️ 生命周期接口鉴权
- 71 的 `GET/POST /api/retention`、`POST /api/maintenance/cleanup` 必须带 `X-Maintenance-Token`，与 `MINERU_MAINTENANCE_TOKEN` 比对；未配置令牌时 fail closed
- 08 服务端转发引擎设置时带维护令牌；未配置时引擎设置只读不可用
- 08 本机清理只删除明确 completed/failed/lost 的任务，未知状态视为活跃；`file_parse_*` 请求目录未超失败保留期不参与容量删除
- 08 设置写接口增加同源校验与引擎字段白名单
- compose/docker-start 增加维护令牌（自动生成到 docker/.env）；132 tests；镜像 `mineru-web:1.2.30`、`mineru-ui:1.0.41`

## [1.2.29] - 2026-12-12

### ✨ 生命周期清理改为每天一次
- 71：启动 60s 后首跑，之后每 **24 小时**一次（`MINERU_RETENTION_INTERVAL_S` 可调）
- 08：启动 120s 后首跑，之后每 **24 小时**一次（`MINERU_UI_RETENTION_INTERVAL_S` 可调）
- 手动 dry-run/清理接口不变；镜像 `mineru-web:1.2.29`、`mineru-ui:1.0.40`

## [1.2.28] - 2026-12-12

### 🛡️ 外部任务 ID 校验与路径脱敏
- 外部（71 直连 API）任务 id 必须为严格 UUID/32 位 hex，拒绝 `../`、`/`、`%`、查询串等；所有转发 URL 统一 quote
- `/api/tasks` 与任务详情的 `result_path` 只返回相对路径，不暴露 71 绝对目录
- 新增非法 id 回归测试（130 passed）；镜像 `mineru-ui:1.0.39`

## [1.2.27] - 2026-12-12

### 🐛 修复生命周期 dry-run 报告
- `released_bytes` 误把“保留量”当“释放量”；改为按实际待删字节计算，并增加 `usage_bytes`
- 镜像 `mineru-web:1.2.27` 部署 71

## [1.2.26] - 2026-12-12

### ✨ 71/08 文件与队列生命周期
- 71 新增保留策略（`config/retention.json`）与每小时清理：结果目录按天数/总量上限最旧优先删除、失败源文件按天数清理、已结束任务记录与 file_list 同步移除；活跃任务跳过
- 71 新增 `GET/POST /api/retention`、`POST /api/maintenance/cleanup?dry_run=1`
- 08 新增本机任务/源文件保留策略与每小时清理；新增 `GET/POST /api/settings`
- 08 系统设置可修改：引擎结果保留天数/容量上限/失败文件天数/任务记录天数 + 本机任务天数，并显示当前引擎占用
- 默认：结果 30 天 / 100GB、失败 7 天、任务记录 30 天、本机 30 天
- 镜像 `mineru-ui:1.0.38`、`mineru-web:1.2.26`；129 tests

## [1.2.25] - 2026-12-12

### ✨ 显示 71 上直接 API 创建的任务
- 08 任务列表合并 71 `/api/tasks` 中本 UI 未记录的任务，标记「API」只读：可看状态/结果/下载，无源文件预览
- 外部任务不可删除/重试，不参与全选/清空；本地任务行为不变
- 实测 71 的 11 个任务全部可见（含 2 个直接 API 任务）；镜像 `mineru-ui:1.0.37` 已部署
- 现状说明：71 结果目录无自动清理；源文件成功后删除，失败任务源文件可能残留；可用 `/api/remove_file`、`/delete_output_files` 手动清理

## [1.2.24] - 2026-12-12

### 🐛 修复中文路径 502 导致中右栏不联动
- 根因：Aster 网关转发前 unquote 路径，中文/空格变成非 ASCII，http.client 抛错返回 502；MinerU 直连正常
- 08 代理对 `/output/raw/...` 采用二次编码绕行（`MINERU_API_QUOTE_TWICE`，默认开）
- 复核联动：PDF 第 3 页 → 右栏定位第 3 页；右栏滚到第 6 页 → PDF 第 6 页；点击块 → PDF 对应 bbox 高亮
- 已把网关问题写入 Aster 文档；镜像 `mineru-ui:1.0.36` 已部署 08:5560

## [1.2.23] - 2026-12-12

### ✨ 任务列表排序
- 正在解析（processing）的任务置顶；其后为等待/排队（按 queue_position），再是已完成、失败/丢失
- 同组内按创建时间倒序；镜像 `mineru-ui:1.0.35` 已部署 08:5560

## [1.2.22] - 2026-12-12

### ✨ 左栏解析档位（4.x Tier）
- 左栏新增「解析档位」下拉：标准（默认）/ 极速预览 flash / 基础 basic（无 VLM）/ 高级 advanced
- 71 `POST /api/upload_with_progress` 增加 `tier` 参数（白名单校验），任务记录/状态返回 `tier`，后台按任务档位调用 `parse_async(tier=...)`
- 08 UI 上传时透传档位；旧调用不传仍为 standard
- 说明：4.4.4 已无独立表格/公式开关，表格公式由档位/VLM 自动处理
- 镜像 `mineru-ui:1.0.34`、`mineru-web:1.2.22` 部署

## [1.2.21] - 2026-12-12

### 🛡️ 块渲染统一走 DOMPurify
- `blockHtml` 所有分支（标题、页眉/页脚/页码、表格、图片、正文）统一 `DOMPurify.sanitize`，修复为提速而移除二次清洗导致的高危存储型 XSS
- 分块渲染与图片/表格效果不变（244 页 3033 块仍约 2s 渲染完）
- 镜像 `mineru-ui:1.0.33` 已部署 08:5560

## [1.2.20] - 2026-12-12

### ✨ 图片/表格渲染与右栏分块
- 图片按页内 bbox 比例设置宽度（20%–70%），并按左右位置对齐；表格块优先渲染 Markdown 表格，不再把表格当图片贴
- Markdown/JSON 改为分块渐进渲染（首块 160 块，其后每块 40/35 块），修复 Markdown 与 JSON 共用渲染令牌导致后续分块停止的 bug
- 实测 244 页/3033 块：300ms 首屏 280 块，约 2s 全部渲染完成；图片宽度/位置按 bbox 生效
- 镜像 `mineru-ui:1.0.32` 已部署 08:5560

## [1.2.19] - 2026-12-12

### ✨ 上传按钮 + 中/右栏加载提速
- 左栏新增「上传文件」按钮，点开显示拖拽面板；左栏整块与拖拽面板都可接收文件
- 选中任务改为**并行加载**：PDF 与解析结果同时取，不再串行
- PDF 改为 pdf.js URL 流式 + Range 读取（实测 206 Partial Content），不再整份下载进内存
- 结果优先渲染 `structured_content`；Markdown 改为「复制时懒加载」+ 结果缓存
- 实测 101MB 已完成任务：PDF 首页 **407ms**、Markdown 首屏 **279ms**
- 镜像 `mineru-ui:1.0.28` 已部署 08:5560

## [1.2.18] - 2026-12-12

### ✨ 解析中进度改为流动条纹
- 大文档解析约 1–2 秒/页，71 的模拟进度会停在 90%，看起来像“卡住”；UI 对处理中任务改用流动条纹 + 实时用时，不再显示假百分比
- 实测：63 页 65s（0.97 页/s）、195 页 365s、244 页 515s、298 页 629s（两条并发时约 0.47 页/s/条）
- 镜像 `mineru-ui:1.0.27` 已部署 08:5560

## [1.2.17] - 2026-12-12

### 🐛 修复全屏后只剩左栏 + 任务用时
- 根因：精简左栏时 HTML 遗留了拖拽区残片，`.main` 被嵌套进左栏，中/右栏被挤出视口（全屏时更明显）；已修复嵌套并做标签配对校验
- 静态资源加版本号 + `no-store`，避免部署后浏览器新旧 HTML/CSS/JS 混用
- 补齐丢失的 `.btn` 基础样式；全屏兜底 `html:fullscreen` 尺寸规则
- 任务卡显示用时：完成 `用时 xm`（start/end 或 processing_time），进行中实时计时，排队显示 `等待 xm`
- 镜像 `mineru-ui:1.0.26` 已部署 08:5560

## [1.2.16] - 2026-12-12

### 🛡️ 上传与错误信息加固
- 上传后缀白名单（PDF/图片），其它类型返回 400，避免把任意内容托管在同源
- 源文件下载固定 `Content-Disposition: attachment` + `X-Content-Type-Options: nosniff`，不信任文件名 MIME
- 提交失败只存稳定错误码（`upstream_rejected/unreachable/...`），上游响应体与异常详情只写服务端日志，不再回传前端
- 失败任务的源文件保留 7 天（`MINERU_UI_FAILED_RETENTION_DAYS`）后启动时清理；删除任务同步删源文件
- 修复镜像缺 `loguru` 导致启动崩溃；镜像 `mineru-ui:1.0.22` 已部署 08:5560；测试 123 passed

## [1.2.15] - 2026-12-12

### 🎨 深色主题专项优化（frontend-design）
- 墨蓝纸感：`#070D16` 底 + 分层 `#0C1420/#0D1522/#0F1826`，去掉大面积径向渐变，只保留右上弱光晕
- 中栏签名元素：**蓝图网格**（28px 细线）承托白色 PDF 纸张，增强“工程文档”气质
- 任务卡改**状态色左边轨**（解析蓝 / 等待琥珀 / 完成绿 / 失败红），降低渐变噪音
- 主按钮收敛为实色 + 内高光；图标按钮统一深色底；补齐键盘焦点环与 reduced-motion
- 浅色主题不受影响；镜像 `mineru-ui:1.0.20` 已部署 08:5560

## [1.2.14] - 2026-12-12

### ✨ 左栏精简 + 全屏
- 左栏只保留品牌、任务列表、底部设置；移除大拖拽区与工作台/文件管理导航
- 上传（＋）与文件管理（文件夹）收进任务列表标题行图标按钮；左栏仍可整块拖拽上传
- 右栏右上角新增全屏按钮（浏览器 Fullscreen API，可再次点击退出）
- 点击任务在中栏显示 PDF、右栏显示 Markdown/JSON
- 镜像 `mineru-ui:1.0.19` 已部署 08:5560

## [1.2.13] - 2026-12-12

### ✨ 上传与租约解耦（方案二，完全后台）
- `/api/upload` 只把文件存到 08 并建本地任务，**立即返回**（实测 16ms）；提交 71、等待租约/加载、解析全部由服务端后台 worker 完成，关闭浏览器不影响
- 任务卡阶段：待提交 → 等待 GPU 租约 → 排队/解析中 → 完成；完成即可查看 PDF/Markdown/JSON
- 后台提交单并发、持久化到 `tasks.json`；服务重启后自动恢复未提交任务
- 本地任务 id 与 71 上游 id 解耦，所有结果/下载接口自动映射；兼容旧版记录
- 新增 `POST /api/task/{id}/retry` 供失败重提；镜像 `mineru-ui:1.0.18` 已部署 08:5560

## [1.2.12] - 2026-12-12

### ✨ 上传进度与拖拽修复
- 上传改为 XHR：显示「发送文件 → 等待 GPU 租约/加载模型 → 解析中」阶段、进度条与已用时间，失败显示具体原因
- 整个左栏都可接收拖拽；全局阻止浏览器直接打开拖入文件
- 上传超时放宽到 6 分钟，与严格让卡的租约/加载时间对齐
- 镜像 `mineru-ui:1.0.17` 已部署 08:5560
- 注：DELETE 等写操作仍无鉴权，等 08 SSO 接入后必须由服务端校验身份

## [1.2.11] - 2026-12-12

### ✨ 任务队列操作 + 左栏视觉提亮
- 任务行增加复选框与删除按钮；「已丢失」任务显示原因提示，可直接删除
- 任务队列标题行增加全选/取消全选、删除选中、清空全部（图标按钮 + 鼠标提示）
- 深色左栏提高对比度：墨蓝分层、白色正文、状态色（成功/警告/危险）更清晰；任务卡加状态色边轨与悬停反馈
- 镜像 `mineru-ui:1.0.16` 已部署 08:5560

## [1.2.10] - 2026-12-12

### 🛡️ PENDING 计数加宽限期
- `count_waiting()` 只把 **最近 300 秒**内创建的 PENDING 计入 waiting（`MINERU_PENDING_WAIT_GRACE_S` 可调）；超过宽限期的孤儿 PENDING 不再永久阻止 unload
- QUEUED 仍然无条件计入；解决“上传中途失败留下 PENDING → 永远不让卡”的可用性风险
- 新增孤儿 PENDING 回归测试（120 passed）；镜像 `mineru-web:1.2.10` 已部署 71

## [1.2.9] - 2026-12-12

### 🛡️ 队列有任务不让卡 + 批量打包直封
- `count_waiting()` 计入 **PENDING + QUEUED**：只要队列里还有自己的任务，`unload` 返回 409，不会把卡让出去导致任务失败
- 文件管理「打包下载」改为**直接封装各任务原始 ZIP**（不再解压重打包），取消 4GiB 解压上限；任务数上限默认 200（`MINERU_UI_BATCH_MAX_TASKS`，0 表示不限制）
- 08 根盘 5TB、空闲 4.6TB，临时文件占用可控
- 镜像：`mineru-ui:1.0.15`（08:5560）、`mineru-web:1.2.9`（71）

## [1.2.8] - 2026-12-12

### 🛡️ 批量打包安全加固
- task_ids 先去重；批量上限可配（`MINERU_UI_BATCH_MAX_TASKS`，默认 50）
- 合并包改为**临时文件 + 64KB 流式复制**，不再整包驻留内存；成员大小累计超限（默认 4GiB）返回 413
- ZIP 成员继续过滤路径穿越；响应改为 `FileResponse`，下载后后台清理临时文件
- 新增批量接口回归测试（4 passed）；镜像 `mineru-ui:1.0.14` 已部署 08:5560

## [1.2.7] - 2026-12-12

### ✨ 左栏隶书字体 + 折叠修复
- 复制标书使用的「阿里妈妈刀隶体」（AlimamaDaoLiTi）到 `mineru_ui/static/fonts/`，用于左栏品牌与按钮/导航
- 修复折叠不缩：`flex: 0 0 300px` 改为折叠时 `flex: 0 0 88px`（此前只改 width/min-width 被 flex-basis 覆盖）
- 镜像 `mineru-ui:1.0.13` 已部署 08:5560

## [1.2.6] - 2026-12-12

### ✨ 文件管理：复选框 / 全选 / 打包下载
- 文件行增加复选框，抽屉工具栏增加全选（含半选态）与已选数量
- 新增 `GET /api/download?task_ids=a,b,c`：把多个任务结果 ZIP 合并为一个下载包（每个任务一个目录，过滤路径穿越，最多 50 个）
- 镜像 `mineru-ui:1.0.12` 已部署 08:5560

## [1.2.5] - 2026-12-12

### ✨ 左栏字体对齐标书 + 深色白字
- 深色模式正文改为纯白（`#fff`），次级文字提亮
- 左栏字号整体放大：导航 14.5px/600、任务名 14.5px、品牌 16.5px/700
- 按标书侧栏样式：34px 渐变图标、16px 圆角、激活态蓝紫渐变白字、hover 右移 2px
- 修复在线状态胶囊样式丢失；镜像 `mineru-ui:1.0.11` 已部署 08:5560

## [1.2.4] - 2026-12-12

### ✨ 标书式图标窄栏 + 文件管理抽屉
- 左栏新增「工作台 / 文件管理」图标导航；折叠按钮改为贴左栏右缘的圆形箭头，折叠后缩为 88px 图标栏（品牌/导航/底部图标保留）
- 「文件管理」点开右侧抽屉：搜索、刷新、上传、打开任务、下载 ZIP、删除本地记录与源文件
- 抽屉打开时任务轮询自动刷新；上传成功后自动关闭抽屉回到工作台
- 镜像 `mineru-ui:1.0.7` 已部署 08:5560

## [1.2.3] - 2026-12-12

### ✨ MinerU UI 布局微调
- 移除顶栏；折叠按钮 ☰ 移入左栏顶部，折叠后保留 56px 窄栏可再展开
- 在线状态移到左栏底部（系统设置区上方）
- 删除「上传 / 新建解析」按钮，上传统一走拖拽区/点击拖拽区
- 镜像 `mineru-ui:1.0.5` 已部署 08:5560

## [1.2.2] - 2026-12-12

### ✨ MinerU UI 对齐 BiaoShu 视觉 + 默认深色
- 按 `/opt/BiaoShu` 设计语言重做：蓝紫渐变背景、玻璃顶栏、胶囊按钮、大圆角卡片、柔和光晕
- 新增完整深色主题并**默认深色**；左栏「浅色模式」开关可切回浅色，偏好本地记忆
- `/api/version` 不再返回内网引擎地址与精确版本（避免信息泄露）
- 镜像 `mineru-ui:1.0.4` 已部署 08:5560

## [1.2.1] - 2026-12-12

### ✨ MinerU UI 左栏通顶与可折叠
- 左栏改为通顶全高，底部固定“系统设置 / 模型与系统参数 / 浅色模式 / 版本 / 用户 / 退出登录”
- 顶栏新增折叠按钮，左栏可收起（状态本地记忆），主区域自动占满
- 新增浅色/深色主题切换与系统设置弹窗；`/api/version` 暴露 UI 版本与引擎地址
- 镜像 `mineru-ui:1.0.2` 已部署 08:5560

## [1.2.0] - 2026-12-12

### ✨ 独立 MinerU WebUI（08:5560）
- 新增 `mineru_ui/`：FastAPI 代理 + 原生三栏界面（左任务队列、中 PDF、右 Markdown/JSON）
- 直接调用 71 API（经 Aster 网关 5555）：上传、任务轮询、markdown、structured_content、ZIP 下载；不接触控制口
- PDF 使用 pdf.js 懒渲染；右栏按 `structured_content.json` 块级渲染，滚动/点击与 PDF 双向联动 + bbox 高亮
- 上传超时与网关租约对齐（read 320s）；已部署为 08:5560 容器 `mineru-ui:1.0.0`
- 新增 UI 基础测试（3 passed）

## [1.1.2] - 2026-12-12

### 🛡️ 引擎身份三态校验
- 新增 `engine_identity_confirmed()`：只有明确观察到存活 `VLLM::EngineCore` 才记录指纹；缺 psutil/查询异常（None）不记录，与 unload 的 fail-closed 探针分开
- `load()` 显存测量失败时显式写 `None`（未知），不再用 `update_cached` 的忽略语义保留旧值；`engine_present` 取后端实际值
- Web 依赖显式锁定 `psutil==7.2.2`（基础镜像已提供）
- 新增三态回归测试（114 passed）

## [1.1.1] - 2026-12-12

### 🛡️ 引擎指纹身份校验
- `track_new_engine_pid` 增加“本容器存在存活 VLLM::EngineCore 子进程”条件，收敛并发启动其它域进程时的误认窗口
- load 后的显存采样不再用“最大进程”兜底（仅读差集指纹），避免把其它域数值写进 health
- 新增回归测试（113 passed）

## [1.1.0] - 2026-12-12

### ✨ Headless 引擎模式（UI 迁到 08）
- 新增 `MINERU_HEADLESS=1`：不挂载 `static/`、`GET /` 返回 `404 {"ok":false,"error":"ui_disabled"}`；`/api/*`、`/file_parse`、控制口不变
- 健康检查统一改为 `GET /api/version`（Dockerfile 与 compose），不再依赖 UI 首页
- 新增 headless 回归测试（112 passed）

## [1.0.2] - 2026-12-12

### 🛡️ 引擎指纹改为“加载前后差集”
- 预加载前记录 GPU 进程集合，加载后只把**新出现**的进程记为 MinerU 引擎；其它域（PaddleOCR）已占卡的进程不再被误认
- 有数值残留时仍以数值为准（fail closed），不用进程名扫描覆盖显存证据
- 新增差集指纹回归测试（110 passed）

## [1.0.1] - 2026-12-12

### 🛡️ unload 不再误判其它域的显存
- `_wait_gpu_released`：shutdown 后以本容器 `VLLM::EngineCore` 进程是否仍在为准；进程已退出时返回 0，不把 PaddleOCR 等其它域的显存当成 MinerU 残留
- `engine_process_present` 忽略已退出的僵尸 VLLM 子进程
- 3.4.5 与 4.x 后端同步修复；新增/更新回归测试（108 passed）

## [1.0.0] - 2026-12-11

### 🚀 升级 MinerU 4.4.4
- 基础镜像 `mineru-base:4.4`：mineru **4.4.4** + vllm **0.30.0**（CUDA 13）
- 小模型 **ONNX CPU**（`MINERU_MODEL_SMALL_BACKEND=onnx`），VLM 用 **vLLM**；默认 `standard` 档
- 解析改用 4.x SDK：`mineru.parser.parse_async` + `ParseResult.save(FileBasedDataWriter)`，保留原有 markdown/图片目录约定（`markdown.md` 重命名为 `<file_name>.md`）
- 控制面新增 `MinerU444Backend`：`get_vlm_predictor` / `ModelSingleton` 预加载，sleep/wake 优先，`shutdown_cached_models` 兜底；保留 is_sleeping 守卫与 fail-closed 显存校验
- 4.x 引擎探测兼容原生异步句柄 `AsyncVlmPredictor._runtime_handle`，sleep/wake 能真正命中 vLLM 引擎
- 预加载与解析统一缓存键：给 `ModelSingleton.get_model` 打幂等补丁注入 `enable_sleep_mode=True`，并传相同的 `max_concurrency`，避免解析时再建第二个引擎（显存翻倍/OOM）
- 4.x 已安装但 SDK 导入失败时 fail closed（不再回退 3.x 空跑并伪装成功）；`end_page_id < 0` 按全部页处理
- `is_sleeping` 探针加超时（0.1–30s）：探针超时/异常时不重复 sleep，直接走 bounded shutdown，避免 unload 被挂住
- 基础镜像 vLLM 0.30 改用 Docker Hub（daocloud 的 0.30.0 返回 unauthorized）；`/file_parse` 临时文件保留原后缀，4.x 可正确识别图片
- 基础镜像支持 `--build-arg EXTRA_CA_CERT_B64=<base64 CA>` 注入构建网络 CA（开发机出口经 TLS 代理时用）；pip 安装回源 `pypi.org`（阿里云镜像只同步到 4.4.3，缺 4.4.4）
- 基础镜像 pip 去掉 `-U`，避免把 vllm 0.30 镜像内按 ABI 编译的 torch/torchvision 升级导致 vllm 导入失败
- Web 镜像依赖与 vllm 0.30 对齐：fastapi 0.136.3 / starlette 1.6.0 / uvicorn 0.53.0 / python-multipart 0.0.32 / loguru 0.7.3 / click 8.5.0，构建后执行 `pip check`
- `SESSION_SECRET` 改为从 `docker/.env` 注入（`docker-start.sh` 自动生成并保持 0600），不再明文写在 compose
- compose 注释修正：4.4.4 仍会读取 `MINERU_VIRTUAL_VRAM_SIZE`，未设置时按实际 GPU 自动探测
- compose 切到 Phase 2：`127.0.0.1:7860:7860`、`127.0.0.1:5557:7861`、`MINERU_CONTROL_AUTO_LOAD=0`
- 兼容 3.4.5/4.x 的版本感知导入；本地无 MinerU 时仍可降级启动
- 严格让卡：控制面未加载/加载失败时，`parse_pdf` 抛出 `ControlNotReady`，`/file_parse` 返回 `503 {"ok":false,"error":"control_unloaded"}`，不再返回示例 Markdown 冒充成功；控制口关闭斜杠重定向（不返回 3xx），注释端口修正为 5557
- `/file_parse`：忽略客户端 `output_dir`，每次请求在 `MINERU_FILE_PARSE_OUTPUT_ROOT`（默认 `./output`）下创建独立 `file_parse_<uuid>` 子目录；`parse_method` 白名单；临时文件名服务端 uuid 生成，失败路径也清理；输出路径固定 `vlm` 并做 containment；`parsed_dirs` 再次校验在输出根内；glob 转义；ZIP/JSON 改用 `parse_pdf` 返回的实际输出目录，修复返回示例内容的问题
- `/file_parse`：先按文件名校验 `parse_method` 与全部文件后缀（不预读内容），再创建 per-request 目录；上传内容逐个读取、写临时文件后立即释放，避免整批请求体驻留内存；响应生成后统一 `rmtree` 回收；客户端 `output_dir` 日志改用截断 `repr`，防换行/控制字符日志注入
- `replace_image_with_base64` 只读取输出目录内的普通文件，拒绝绝对路径与 `../` 穿越，修复任意文件读
- 新增 4.x 后端/解析/路径/ZIP/图片读取/请求目录回收/严格模式错误传播测试（103 passed）

## [0.10.9] - 2026-12-12

### 🛡️ 严格让卡返回明确失败
- 控制面新增 `ControlNotReady`：`before_parse` 在未加载/加载失败时抛出
- `parse_pdf` 不再把控制面拒绝吞成 `None`；`/file_parse` 返回 `503 {"ok":false,"error":"control_unloaded"}`，不再用示例 Markdown 冒充成功
- 控制口 `redirect_slashes=False`（Aster 契约不返回 3xx）；口子注释端口修正为 5557
- 新增 3 个回归测试（83 passed）

## [0.10.8] - 2026-12-12

### 🛡️ /file_parse 请求目录回收与日志注入防护
- 先按文件名校验 `parse_method` 与全部文件后缀（不预读内容），再创建 `file_parse_<uuid>` 目录，400 路径不再留下空目录
- 上传内容逐个读取、写临时文件后立即释放，避免整批请求体同时驻留内存
- 响应生成后统一 `rmtree` 回收 per-request 目录（ZIP 已写入独立 `zip_path`，不影响下载），避免长期堆积占满磁盘
- 临时文件写入失败/读取异常时也保证清理
- 客户端 `output_dir` 日志改为截断 `repr`，防止换行/控制字符注入日志
- 新增 `tests/test_file_parse_cleanup.py`（回归测试）

## [0.10.7] - 2026-12-11

### 🛡️ /file_parse 忽略客户端 output_dir
- 每次请求在 `MINERU_FILE_PARSE_OUTPUT_ROOT` 下创建独立的 `file_parse_<uuid>` 子目录，客户端 `output_dir` 被忽略（仅告警）
- 读取只在这个 per-request 子目录内进行，避免通过共享根目录跨任务读取（IDOR）
- 新增回归测试（74 passed）

## [0.10.6] - 2026-12-11

### 🛡️ /file_parse 与图片读取安全加固
- `/file_parse`：`parse_method` 白名单；第二个临时文件也用服务端 uuid；输出路径固定 `vlm`，不使用客户端参数拼路径；`glob` 转义
- `replace_image_with_base64` 只读取输出目录内的普通文件，拒绝绝对路径与 `../` 穿越，修复任意文件读
- 新增路径/图片读取回归测试（73 passed）

## [0.10.5] - 2026-12-11

### 🛡️ 严格模式启动不预加载 / `/file_parse` 路径限制
- `main()` 只有在显式 `MINERU_CONTROL_AUTO_LOAD=1` 时才启动预加载
- 默认严格模式启动状态为 `unloaded`，不占卡；模型加载只由网关拿到租约后经 `/control/load` 触发
- `/file_parse` 的 `output_dir` 必须位于 `MINERU_FILE_PARSE_OUTPUT_ROOT`（默认 `./output`）内；临时文件名改为服务端生成，修复任意路径写入
- 新增 `_should_preload_at_startup` / `_safe_file_parse_output_dir` 回归测试（69 passed）

## [0.10.4] - 2026-12-11

### 🛡️ 控制面 sleep 防护与默认严格让卡
- `unload` 前检查 `engine.is_sleeping()`：已睡且残留 `gpu_mem_mb < 1GiB` 直接返回，避免对已 sleeping 引擎重复 sleep（vLLM 0.21 会报空消息异常）
- sleep 异常日志改为带异常类型与 `repr`，便于定位；shutdown 兜底不变
- `MINERU_CONTROL_AUTO_LOAD` **默认改为 `0`（严格让卡）**：只有显式 `1/true/yes/on` 才允许无租约自动加载，并在启动时输出告警
- 新增回归测试：已 sleeping 跳过、严格默认模式

## [0.10.3] - 2026-12-11

### ✨ 任务状态增加等待/排队字段
- `GET /api/task/{id}` 新增 `waiting`、`queued`、`queue_position`
- `PENDING` / `QUEUED` → `waiting=true`；`QUEUED` 附带 1-based FCFS 队列位置，其它状态为 `null`
- 不改现有字段与接口，供 PaddleOCR UI 阶段二展示 waiting/排队
- 新增 `tests/test_task_status_fields.py`（62 passed）

## [0.10.2] - 2026-12-11

### 🔧 控制口改用 5557
- 71 的 `5556` 已被 `ragflow-server` 占用（`0.0.0.0:5556->80`），控制口改为宿主 `127.0.0.1:5557 → 容器 7861`
- compose / README / CLAUDE.md 同步；Aster Agent 需把 `IMAGEHUB_OCR_CONTROL_URL` 改为 `http://127.0.0.1:5557`
- 控制口仍仅回环、带 `X-Control-Token`；业务口 `5555 → 7860` 不变

## [0.10.1] - 2026-12-11

### 🔒 控制面安全加固
- 修复显存测量 fail-open：NVML 查询失败不再被当作 0 MB；若 EngineCore 进程仍存在，`unload` 返回失败而不是谎报 released
- 新增 `MINERU_CONTROL_AUTO_LOAD`（默认 `1`，保留 Aster 契约的 5555 直连自动加载兜底）；设为 `0` 时严格让卡，未加载期间业务请求失败，只接受带令牌的 `/control/load`
- 新增 NVML 查询失败、EngineCore 存活/退出、严格加载模式的回归测试（57 passed）

## [0.10.0] - 2026-12-11

### ✨ OCR 控制面：接入 Aster 中心调度
- 新增本机回环控制口 `127.0.0.1:5556 → 容器 7861`，业务口 `5555 → 7860` 保持不变
- 新增 `GET /control/health`、`POST /control/unload`、`POST /control/load`（`GET /control/status` 可选）
- 控制口统一校验 `X-Control-Token`，值来自 `MINERU_CONTROL_TOKEN`；未配置令牌时控制口不启动（fail closed）
- `unload` 优先 vLLM `sleep(level=1)`（启动时 `enable_sleep_mode=True`），残留显存超过 1 GiB 自动降级 `shutdown()`；容器保持运行
- busy 判定：`active_requests > 0` 或 `waiting_requests > 0` → `409 {"error":"busy"}`；60s 内完成返回 200，超时返回 202
- `load` 返回实际 `load_ms`；首个业务请求可自动唤醒/加载作为 5555 直连兜底
- `parse_pdf()` 统一统计在途请求，`TaskManager.count_waiting()` 统计排队任务
- compose 增加控制口映射与 `MINERU_CONTROL_TOKEN`；`docker/docker-start.sh` 首次自动生成 `docker/.env`（0600，不提交）

## [0.9.7] - 2026-11-05

### ⚡ 文件列表分页（每页 100）
- 前端只渲染当前页：文件数 1848 时每次重建从 1848 张卡片降到 100 张，滚动/翻页不再卡顿
- 分页数学集中到 `MinerUUtils.paginate()`：页码越界自动收敛到有效页
- 新增上一页/下一页、页码与区间提示；UI 新上传自动回到第一页
- 新增 `tests/test_pagination.py`：node 验证分页数学 + 检查前端/模板接线
- 本次仅前端分页；轮询仍全量拉取 `/api/tasks`、`/api/file_list`，服务端分页与增量轮询留待后续

## [0.9.6] - 2026-09-09

### 🐛 修复"开始转换"点了没反应
- **根因 1（后端）**：`clear_all` 直接置队列 IDLE 但没重置工人标志，工人退出后 `_workers_started` 残留 True → 后续启动队列不拉起工人 → 任务永远 QUEUED 空转；改为走 `stop_queue()`
- **根因 2（前端）**：`startConversion`/`updateConvertButtonState` 把"队列运行中"当异常拦截（串行时代遗留），而队列常驻运行是正常设计——按钮不再禁用，上传入队即由工人消化
- 新增回归测试：stop_queue 必须重置工人标志

## [0.9.5] - 2026-09-09

### 🐛 修复转换完成后文件大小显示 0 Bytes
- 根因：转换完成即删除上传原件（`os.remove`），v0.8.1 的磁盘 stat 回填因此失效
- 上传时把字节数记入 `TaskInfo.size` 并贯通 file_list.json（不再依赖磁盘文件存在）
- `/api/file_list` 回填升级：size=0 条目依次尝试 ①上传原件 ②结果目录 `*_origin.pdf`（**历史已完成条目也能回填出真实大小**）
- 容器时区修正：compose 增加 `TZ=Asia/Shanghai`（此前容器 UTC，任务时间/日志慢 8 小时）

## [0.9.4] - 2026-09-09

### 🐛 修复来源徽章不显示
- 前端三条数据通路补齐 `origin` 字段：本地创建（UI 上传即标 ui）、服务端列表合并、任务状态轮询（updateFileDataFromTask）
- 轮询局部刷新路径补插徽章（此前只有整卡重建才渲染）
- 徽章插入改用安全 DOM API（createElement/textContent）

## [0.9.3] - 2026-09-09

### 🐛 修复登录回跳
- yz-login 按注册应用 URL 跳回**根路径** `/?ticket=xxx`，v0.9.1 只在 `/callback` 验票导致未登录循环；现 `GET /` 带 ticket 参数时直接走验票签发流程

## [0.9.2] - 2026-09-09

### ⚡ 双道并发：UI / API 各 2 任务（总 4）
- 全局 Semaphore(2) 拆为 `ui_slots`/`api_slots` 双道：UI 任务与外部 API 任务各占 2 并发，互不影响
- 队列工人改为 2 UI + 2 API，`_pick_next_task(lane)` 按道取任务（避免队头阻塞）
- `/file_parse` 同步转换走 api_slots；旧后台路径按任务 origin 取本道槽位
- `/api/queue/status` 新增 `lane_processing` 双道占用明细（纯增量）
- **任务来源标记**：`upload_with_progress` 新增可选 `source` 表单字段（UI 传 `ui`，外部默认 `api`，对现有调用零影响）；`TaskInfo.origin` 贯通 file_list.json
- **文件卡片来源徽章**：🖥️ UI / 🔗 API（一眼分辨浏览器上传与外部程序调用）

## [0.9.1] - 2026-09-09

### 🔐 yz-login 统一登录（方式一：ticket 回调，应用 ID 15）
- **只保护 UI 页面**：`GET /` 未登录 302 到 yz-login 登录页；**所有 API 端点（/file_parse、/api/upload_with_progress 等）全部放行，外部调用方零影响**
- 新增路由：`/callback`（ticket 验票→签发会话）、`/logout`、`/api/auth/me`
- 会话为 HMAC 签名 Cookie（HttpOnly/SameSite=Lax/12h，标准库实现，无新增第三方依赖）；密钥走 `SESSION_SECRET` 环境变量（compose 已配固定值，重启不掉线）
- header 新增登录用户芯片（姓名 + 退出）
- `src/auth.py` 新模块；yz-login 验票用标准库 urllib（容器无新增 pip 依赖）

## [0.9.0] - 2026-09-09

### ⚡ 队列 2 并发（工人模型）
- **串行 → 2 并发**：`processing_lock` 单循环改为 2 个工人协程共享 FIFO，**任一任务完成立即取下一个**（不等另一个工人）
- **原子取任务**：`_pick_next_task()` 取出即标记 PROCESSING（事件循环内无 await，两工人不会取到同一任务）
- **全局 GPU 槽位**：`task_manager.gpu_slots = Semaphore(2)`，队列工人、`/file_parse` 同步转换、旧后台处理路径三方共享，任何时刻 GPU 上最多 2 个任务
- `/api/queue/status` 新增 `current_processing_tasks`（列表）与 `max_concurrent` 字段（纯增量，旧字段保留）
- 停止队列语义：在跑的任务跑完，不再取新任务
- 实测吞吐：串行 3.18 页/s → 2 并发 4.49 页/s（+41%）
- 新增 `tests/test_concurrency.py`（2 工人重叠/原子取任务验证）

### 🐛 修复
- 恢复被误提交清空的 `config/file_list.json`（v0.8.1 提交混入的截断版本）
- `src/task/processor.py` 旧后台路径残留的 `vlm-sglang-engine` 后端名更正为 `vlm-engine`

## [0.8.2] - 2026-09-04

### ✨ 队列徽章语义补全
- 新增「待启动」状态：有任务排队但队列未启动时显示 🟠 待启动 · n 排队（此前显示"队列空闲"，易造成"有任务却没在跑"的误解）
- `/file_parse` 同步转换不经队列的盲区：有 processing 状态文件时徽章也显示"转换中"

## [0.8.1] - 2026-09-04

### 🐛 修复
- **外部调用方 URL 编码文件名导致 500**：上传接口（`/api/upload_with_progress`、`/file_parse`、`/convert_to_pdf`）收到 `%XX` 编码形态文件名时先 `unquote` 还原再落盘，根治"编码后每汉字膨胀 9 字节、超长中文名突破 255 字节上限报 Errno 36"导致的上传失败
- 文件名显示截断长度收紧（卡片 38 字符、输出目录 50 字符），修复轮询局部刷新时错误信息块被进度条覆盖的问题
- **外部 API 上传文件大小显示 0 Bytes**：`/api/file_list` 对 size 为 0 的条目从磁盘上传文件 stat 真实大小回填（含历史条目），不再写死 0

## [0.8.0] - 2026-09-04

### 🐛 前端显示修复
- **文件名 URL 编码显示**：部分外部调用方上传时文件名已是百分号编码形态（如 `GB%2050736-2012%20...pdf`），卡片/详情/下载提示/输出列表统一解码后显示（原始名仍作数据键与 API 参数，后端存储逻辑不变）
- **文件名长度控制**：中间截断保留首尾与扩展名（`GB 50736-2012 民用建筑…设计规范(书签版).pdf`），CSS 省略号作双保险
- **失败原因可见**：任务卡片直接展示后端已下发的 `errorMessage`（此前只显示"❌ 失败/错误"，无法获知失败原因）
- **工具栏按钮溢出修复**：文件列表 / 输出目录的头部按钮组（刷新/全选/删除/打包下载等）在窄面板下换行显示，不再被挤出屏幕
- **XSS 加固**：文件名、错误信息等用户可控文本插入 innerHTML 前统一 HTML 转义（`MinerUUtils.escapeHtml`）

### ✨ 新功能
- **队列运行状态徽章**：header 新增实时状态指示（🟢 转换中 · n 排队 / ⚪ 队列空闲 / 🟡 已暂停），复用 `/api/queue/status` 轮询，一眼可见是否有转换任务运行

### 🎨 UI 美化
- header 重设计：左侧品牌区（M 标识 + 标题/副标题），右侧队列徽章 + 版本号
- 控制面板分组卡片化：「基础设置」（页数/后端引擎+说明）与「识别选项」（公式/表格）
- 按钮体系统一：主操作渐变实心，次要操作描边，危险操作红色描边，36px 等高
- 表单控件 hover/focus 态（聚焦光圈）、上传区/卡片视觉统一（白底 + 细边框 + 轻阴影）

### ⬆️ 依赖升级
- **MinerU 3.3.x → 3.4.5**：PDF 文本提取代理对 Unicode 修复、字体分析增强、DOCX 表格/样式修复等（无破坏性变更，vllm 0.21.0 兼容 `<0.22.0` 约束）
- 基础镜像 `mineru-base:3.3` → `mineru-base:3.4`，pip 锁区间 `mineru[core]>=3.4.5,<3.5`

## [0.7.1] - 2026-06-17

### 🎨 UI 全屏化
- 主容器取消 1400px 限宽，改为占满屏幕宽度；body 去掉外留白
- 各区域（左侧 PDF 预览、右侧 md rendering / Markdown text / 输出文件）随全宽自适应扩大（flex 布局）
- 固化文件列表任务卡片点击预览：点击任务卡片 → 左 PDF 预览 + 右 md/text/输出文件（v0.7.0 已加 click 绑定，本版完善 results 无缓存时从后端按 taskId 取 md）

## [0.7.0] - 2026-06-17

### 🐳 Docker 化部署（基于官方 MinerU docker）
- **基础镜像 mineru-base:3.3**：采用上游官方 china 版 Dockerfile（daocloud + 阿里云 pip + modelscope），内置 mineru 3.x + vllm 0.21.0 + 全部模型
- **定制镜像 mineru-web**：`FROM mineru-base:3.3` 叠加本仓库 FastAPI 后端 + 纯 HTML 前端，单容器部署（前后端同容器）
- **docker 目录化**：Dockerfile/compose.yaml/docker-start.sh/mineru-base.Dockerfile 集中到 `docker/`，删除根目录旧 docker 文件

### 🔧 后端固定 vlm-engine（vllm）
- 移除 pipeline / vlm-sglang-client / vlm-transformers 等后端选项，统一 `vlm-engine`
- `gradio_app.py` 的 `ModelSingleton.get_model` 改为 `"vlm-engine"`；底层推理框架从 sglang 切换到 vllm（mineru 3.x）
- 前端后端选择 `<select>` 只保留 VLM Engine

### 🏷️ 版本管理
- 版本单一来源：CHANGELOG.md（FastAPI version、/api/version 统一通过 `_project_version()` 动态读取，消除多处硬编码不一致）
- 界面显示项目版本 + MinerU 引擎版本；`/api/version` 返回 `{version, mineru_version}`

### 🚀 生产部署（192.168.0.71）
- 停用旧 mineru-gradio（2.2.2 + sglang），切换为单容器 mineru-web
- daemon.json 配置稳定 DNS；构建用 `DOCKER_BUILDKIT=0`；apt 步骤允许失败跳过（容器内 apt DNS 异常，vlm-engine 不依赖 libgl/fonts）

## [0.6.1] - 2025-10-04

### 📦 下载功能优化
- **混合选择支持**: 优化打包下载功能，支持文件和目录的混合选择
- **智能匹配算法**: 改进文件匹配逻辑，支持精确匹配和智能匹配
- **ZIP打包优化**: 分别处理文件和目录的打包逻辑，提高打包效率
- **错误处理改进**: 提供更详细的错误信息和日志记录
- **向后兼容**: 保持所有现有API接口不变，确保现有功能正常使用

### 🧪 测试完善
- **下载功能测试**: 新增完整的下载功能测试套件
- **文件类型检测**: 验证文件和目录的正确识别
- **打包逻辑验证**: 测试ZIP文件的正确生成和内容完整性

### 📚 文档更新
- **下载优化文档**: 新增详细的下载功能优化说明文档
- **使用指南**: 提供完整的使用方式和API接口说明
- **技术实现**: 详细说明优化后的数据结构和算法

### 🏗️ 代码结构优化
- **JavaScript分离**: 将index.html中的大型JS代码分离到独立文件
- **模块化设计**: 创建utils.js工具库和api.js API客户端
- **代码组织**: 提高代码可维护性和可读性
- **向后兼容**: 保持所有原有功能不变，无缝迁移

### 🎨 界面简化
- **删除后台处理卡片**: 移除"后台处理已启动"通知卡片，简化界面
- **代码清理**: 删除相关的JavaScript方法和DOM操作代码
- **用户体验优化**: 去除不必要的后台处理提示，界面更加简洁
- **按钮文本优化**: 更新转换按钮文本，去除"后台处理"相关描述

## [0.6.0] - 2025-10-04

### 🏗️ 架构重构
- **模块化重构**: 将gradio_app.py中的任务相关模块拆分为独立的模块文件
- **目录结构优化**: 创建src/task、src/file、src/utils目录，按功能分组组织代码
- **代码可维护性**: 从2269行单体文件拆分为8个独立模块，提高代码可读性和维护性

### 📁 新增模块结构
- **任务管理模块** (`src/task/`):
  - `models.py`: TaskStatus、QueueStatus、TaskInfo类定义
  - `manager.py`: TaskManager任务管理器核心实现
  - `processor.py`: 后台任务处理逻辑
- **文件处理模块** (`src/file/`):
  - `manager.py`: 文件列表管理功能
  - `handler.py`: 文件名处理、图片转换等工具函数
  - `pdf_processor.py`: PDF解析和处理功能
- **工具模块** (`src/utils/`):
  - `vram.py`: 显存管理和检查功能
  - `helpers.py`: 辅助工具函数

### 🚀 启动方式优化
- **专用启动脚本**: 新增`run_gradio.py`，自动处理Python路径问题
- **导入问题修复**: 解决`ModuleNotFoundError: No module named 'src'`错误
- **多种启动方式**: 支持直接运行、Shell脚本、专用启动脚本等多种方式
- **启动测试工具**: 新增`test_startup.py`和`fix_imports.py`测试和修复工具

### 🧪 测试覆盖
- **完整测试套件**: 创建`tests/test_refactoring.py`验证所有模块功能
- **导入测试**: 确保所有模块能正确导入和初始化
- **功能验证**: 测试任务管理、文件处理、显存管理等核心功能

### 📚 文档完善
- **重构文档**: 新增`docs/REFACTORING_SUMMARY.md`详细说明重构内容
- **使用指南**: 提供多种启动方式和问题解决方案
- **模块说明**: 详细描述各模块职责和接口

### 🔧 技术改进
- **向后兼容**: 保持所有原有API接口不变，不影响前端调用
- **路径管理**: 自动添加项目根目录到Python路径，解决导入问题
- **错误处理**: 改进模块导入错误处理和用户友好的错误提示

### 🎯 影响
- 代码结构更清晰，便于维护和扩展
- 模块职责单一，提高代码复用性
- 支持独立开发和测试各个功能模块
- 解决了大文件难以维护的问题
- 为后续功能扩展奠定了良好基础

---

## [0.5.9] - 2025-01-15

### 🎨 界面优化
- **进度条布局重构**: 重新设计下载进度弹窗布局，将详细信息移到进度条上方
- **百分比居中显示**: 修复百分比文字在进度条下方不居中的问题
- **字体大小控制**: 调整百分比文字字体大小为0.8em，提升可读性
- **进度条撑满宽度**: 确保进度条完全撑满弹窗宽度

### 🔧 CSS样式修复
- **选择器优先级**: 为下载进度弹窗相关样式添加`.download-progress-modal`前缀，解决样式冲突
- **布局优化**: 使用flexbox布局确保百分比文字正确居中显示
- **进度条显示**: 修复进度条消失问题，使用绝对定位确保填充条正确显示
- **样式隔离**: 为不同场景的进度条添加命名空间，避免样式相互影响

### 📊 技术改进
- **CSS架构优化**: 重构进度条相关CSS，使用更精确的选择器
- **布局稳定性**: 改进弹窗布局结构，确保各元素正确定位
- **样式一致性**: 统一进度条在不同场景下的显示效果

### 🎯 影响
- 下载进度弹窗布局更加合理，信息层次清晰
- 百分比文字正确居中显示，字体大小适中
- 进度条完全撑满宽度，视觉效果更佳
- 解决了样式冲突和显示异常问题

---

## [0.5.8] - 2025-10-03

### 🎨 界面优化
- **进度显示**: 隐藏进度条上方的'正在打包xx'文字，只显示百分比
- **文件名处理**: 限制文件名长度，防止超出弹窗边界
- **省略号显示**: 过长文件名使用省略号显示

### 🔧 改进
- **UI优化**: 优化下载进度弹窗的用户界面
- **响应式布局**: 改进detail-value的显示样式
- **用户体验**: 提升弹窗内容的可读性和美观性

### 📊 技术改进
- **CSS样式**: 添加max-width、overflow、text-overflow等样式属性
- **元素选择**: 专门针对currentDir元素进行样式优化
- **布局优化**: 优化进度弹窗中的元素布局

### 🎯 影响
- 下载进度弹窗界面更加简洁美观
- 长文件名不会破坏弹窗布局
- 提升用户在查看下载进度时的体验

---

## [0.5.7] - 2025-10-03

### 🚀 功能优化
- **实时进度轮询**: 实现后台线程+轮询机制实时进度更新
- **进度查询接口**: 添加/download_progress/{task_id}接口查询进度
- **实时统计**: 实时更新已打包目录数，解决进度信息不变化问题

### 🔧 改进
- **后台打包**: 实现后台线程执行打包任务，支持进度跟踪
- **轮询机制**: 前端使用轮询获取实时进度，替代SSE方案
- **进度存储**: 使用全局字典存储打包进度信息
- **进度显示**: 实时更新已打包目录数，解决'已打包目录数:没有变化'的问题

### 📊 技术改进
- **线程安全**: 使用后台线程处理耗时打包任务
- **进度跟踪**: 实现打包进度的实时跟踪和更新
- **错误处理**: 增强进度查询的错误处理能力
- **资源管理**: 优化临时文件的创建和清理

### 🎯 影响
- 用户可实时看到打包进度，包括正在打包目录、已打包目录数等
- 解决进度条信息静态不变的问题
- 提升大文件批量下载的用户体验

---

## [0.5.6] - 2025-10-03

### 🚀 功能优化
- **实时进度更新**: 实现SSE（Server-Sent Events）实时进度更新
- **实时统计**: 实时更新已打包目录数，解决进度信息不变化问题
- **精确反馈**: 提供更精确的打包进度反馈

### 🔧 改进
- **SSE实现**: 添加download_all_with_progress接口，提供实时打包进度
- **前端处理**: 修改downloadAllOutputs和downloadAllResults方法，处理实时进度流
- **文件下载**: 改进download_file接口，支持直接下载生成的文件
- **进度显示**: 实时更新已打包目录数，解决'已打包目录数:没有变化'的问题

### 📊 技术改进
- **流式响应**: 实现流式数据传输，实时反馈打包进度
- **事件处理**: 使用SSE技术处理服务端事件
- **错误处理**: 增强实时进度传输的错误处理能力
- **资源管理**: 优化临时文件的创建和清理

### 🎯 影响
- 用户可实时看到打包进度，包括正在打包目录、已打包目录数等
- 解决进度条信息静态不变的问题
- 提升大文件批量下载的用户体验

---

## [0.5.5] - 2025-10-03

### 🚀 功能优化
- **下载进度显示**: 输出文件打包下载和文件列表全部下载都弹出进度条窗口
- **详细进度信息**: 进度条显示=已打包目录数/总共的目录数，显示正在打包xx目录等信息
- **实时统计**: 显示正在打包目录、已打包目录数、总共的目录数

### 🔧 改进
- **输出文件下载**: downloadAllOutputs方法支持详细的进度显示
- **全部下载**: downloadAllResults方法支持详细的进度显示
- **进度条UI**: 优化进度条窗口UI，展示更丰富的打包信息
- **用户体验**: 提升下载过程的可见性和用户反馈

### 📊 技术改进
- **进度更新**: 改进updateDownloadProgress方法，支持显示详细打包信息
- **参数传递**: 扩展进度方法参数，支持当前目录、已打包数、总数等信息
- **交互优化**: 改进下载过程中的用户交互体验

### 🎯 影响
- 用户可以清楚了解下载进度和打包状态
- 提升大量文件下载时的用户体验
- 透明化后台打包过程，减少用户等待焦虑

---

## [0.5.4] - 2025-10-03

### 🚀 功能优化
- **PDF预览优化**: 只在文件开始处理时刷新一次PDF预览，之后不再自动刷新
- **列表刷新策略**: 任务完成时刷新整个文件列表，确保文件排列顺序正确
- **状态变化检测**: 检测文件进入处理中状态时刷新整个列表

### 🔧 改进
- **智能预览切换**: 优化autoPreviewTick逻辑，根据状态变化智能选择预览内容
- **性能提升**: 减少不必要的界面刷新，提升整体性能
- **用户体验**: 优化界面响应逻辑，提供更流畅的用户体验

### 📊 技术改进
- **状态标志**: 添加hasNewProcessing和hasCompletedTask标志检测状态变化
- **预览控制**: 根据用户手动锁定预览状态智能控制预览切换
- **列表更新**: 仅在必要时重绘整个文件列表

### 🎯 影响
- 减少不必要的PDF预览刷新，节省资源
- 确保文件列表在重要状态变化时正确显示
- 提升长时间处理任务时的界面性能

---

## [0.5.3] - 2025-10-03

### 🚀 性能优化
- **卡片更新优化**: 实现只更新状态变化的文件卡片，而非重绘整个列表
- **选择性刷新**: 只刷新处理中卡片，其他卡片仅在状态变化时更新
- **DOM操作减少**: 使用data属性定位特定卡片，减少不必要的DOM重排

### ✨ 新增
- **单卡片更新方法**: 添加updateSingleFileCard方法，专门用于更新单个文件卡片
- **卡片标识**: 为每个文件卡片添加data属性，便于精确更新

### 🔧 改进
- **更新策略优化**: 优化updateAllFileStatuses方法，仅在状态变化时更新特定卡片
- **性能提升**: 提升大量文件时的界面响应性能
- **资源使用**: 减少不必要的DOM操作，节省浏览器资源

### 📊 技术改进
- **精确更新**: 根据状态变化精确更新对应UI元素
- **性能监控**: 保留整体更新逻辑用于重要的状态变化（如活跃任务数变化）
- **用户体验**: 保持流畅的用户体验，即使在处理大量文件时

### 🎯 影响
- 处理大量文件时界面响应更加流畅
- 减少不必要的DOM操作，节省浏览器资源
- 提升用户在长时间处理任务时的体验

---

## [0.5.2] - 2025-10-03

### 🐛 修复
- **重复添加问题**: 修复刷新页面或重新进入web时任务列表重复添加的问题
- **队列启动重复**: 确保开始转换后如果队列启动，转换按钮不可再次点击
- **文件同步机制**: 修复点击开始转换后file_list.json中文件莫名增加的问题
- **任务重用逻辑**: 修复上传相同文件名任务时的重复创建问题

### ✨ 新增
- **智能同步机制**: 前端和后端文件列表同步时使用taskId作为主要标识符，避免重复
- **状态一致性**: 强化file_list.json与服务器端任务队列的状态一致性

### 🔧 改进
- **上传逻辑优化**: 修改upload_with_progress方法，避免重复创建相同文件任务
- **同步逻辑优化**: 优化syncFileListToServer方法，只同步服务器端没有的文件
- **数据合并策略**: 修改api_set_file_list方法，实现文件列表的合并而非覆盖
- **任务管理**: 强化TaskManager中的任务状态与file_list.json的一致性

### 📊 技术改进
- **重复检测**: 使用taskId作为唯一标识符，而非仅依赖文件名
- **数据一致性**: 确保刷新前后端状态保持一致
- **队列安全**: 队列运行时禁止重复启动转换任务

### 🎯 影响
- 刷新页面或重新进入web时不再出现重复任务
- 点击开始转换后按钮正确禁用，防止重复提交
- 任务队列与file_list.json保持完全一致
- 提升多客户端同时使用时的数据一致性

---

## [0.5.1] - 2025-09-28

### 🐛 修复
- **状态同步竞争条件**: 修复前端轮询覆盖后端状态更新导致的队列中文件不会转变为处理中的问题
- **线程安全问题**: 解决前端syncFileListToServer完全覆盖file_list.json的竞争条件
- **状态回退问题**: 修复后端更新PROCESSING状态后前端立即覆盖回QUEUED的问题

### 🔧 改进
- **智能文件同步**: 前端只同步新增文件，不覆盖现有文件状态
- **状态一致性**: 确保后端状态更新不被前端轮询覆盖
- **性能优化**: 使用Set提高文件名查找效率，减少不必要的网络传输
- **日志记录**: 添加同步文件数量日志，便于调试和监控

### 📊 技术改进
- **避免状态覆盖**: 前端先获取服务端文件列表，只推送服务端没有的新文件
- **线程安全优化**: 保持后端file_list_lock保护，优化前端同步逻辑
- **错误处理增强**: 保持完整的错误处理机制，提高系统稳定性

### 🎯 影响
- 队列中文件能够正确转变为处理中状态
- 用户不再看到状态回退的异常情况
- 系统状态同步更加可靠和一致
- 提高长时间处理任务的用户体验

---

## [0.5.0] - 2025-09-28

### ✨ 新增
- **进度模拟器机制**: 实现智能进度模拟器，从20%开始每2秒增加2%，提供连续的进度反馈
- **平滑进度推进**: 进度条从20%平滑推进到90%，覆盖更长的处理时间
- **异步并行处理**: 进度模拟器与实际处理任务并行运行，不影响处理性能
- **智能进度衔接**: 模拟进度结束后无缝衔接到真实进度(95%-100%)

### 🔧 改进
- **用户体验大幅提升**: 解决进度卡顿问题，提供35秒连续进度反馈
- **系统架构简化**: 移除冗余配置文件tasks.json和queue_status.json，简化系统架构
- **状态同步优化**: 修复tasks.json和file_list.json状态不同步的问题
- **内存状态管理**: 使用内存状态管理，减少文件I/O操作和权限问题

### 🐛 修复
- 修复进度卡在30%的问题，添加详细的进度更新机制
- 修复进度卡在50%的问题，实现进度模拟器机制
- 修复进度卡在66%的问题，修正进度模拟器的循环逻辑
- 修复文件状态同步问题，确保tasks.json和file_list.json状态一致
- 修复"No such file or directory"配置文件错误

### 📊 性能优化
- 减少文件I/O操作，提高系统响应速度
- 优化进度更新机制，提供更流畅的用户体验
- 简化系统架构，降低维护成本
- 移除66行冗余代码，提高代码质量

### 🎯 影响
- 用户看到从20%到90%的平滑进度推进，不再担心程序卡死
- 系统启动更快，不再需要加载配置文件
- 减少文件依赖，提高系统稳定性
- 提供更好的长时间处理任务用户体验

---

## [0.4.0] - 2025-09-28

### ✨ 新增
- **用户选择下载**: 输出文件打包下载支持用户选择特定文件，不再限制于已完成状态
- **灵活文件匹配**: 实现双重查找机制，支持文件名直接匹配和模糊匹配
- **选择验证机制**: 添加用户选择验证，确保至少选择一个文件才能下载
- **智能目录查找**: 通过文件名和taskId两种方式查找对应的输出目录

### 🔧 改进
- **下载逻辑优化**: 移除状态检测限制，允许下载输出目录中的任意文件
- **用户体验提升**: 用户完全控制要下载的文件，支持批量选择和管理
- **错误处理增强**: 提供更详细的错误信息和用户提示
- **文件管理灵活性**: 支持选择任意输出文件进行打包下载

### 🐛 修复
- 修复输出文件打包下载只能下载已完成文件的问题
- 修复用户无法选择特定输出文件进行下载的问题
- 修复文件匹配逻辑不够灵活的问题

### 📊 性能优化
- 优化文件查找算法，提高目录匹配效率
- 改进批量文件处理逻辑，减少不必要的状态检查

### 🎯 影响
- 用户可以选择输出目录中的任意文件进行下载
- 提供更灵活的文件管理和批量下载功能
- 移除对文件处理状态的依赖，提高下载成功率
- 支持更精细化的文件选择和下载控制

---

## [0.3.0] - 2025-09-28

### ✨ 新增
- **下载进度条**: 为所有下载功能添加弹出进度条窗口，提供实时下载状态反馈
- **单个文件下载进度**: 单个文件下载时显示进度条，包括开始下载、正在处理、准备下载、下载完成等状态
- **输出文件下载进度**: 输出文件打包下载时显示进度条，包括获取文件列表、正在打包、准备下载等状态
- **进度条动画**: 进度条窗口带有平滑的动画效果，提升用户体验

### 🔧 改进
- **下载体验优化**: 所有下载操作都有进度反馈，用户清楚了解下载状态
- **错误处理增强**: 下载失败时在进度条中显示错误信息，并提供自动隐藏机制
- **UI一致性**: 单个文件下载、全部文件下载、输出文件下载使用统一的进度条UI
- **自动隐藏机制**: 下载完成后自动隐藏进度条，失败时延迟隐藏以便用户查看错误信息

### 🐛 修复
- 修复单个文件下载时没有进度反馈的问题
- 修复输出文件打包下载时没有进度显示的问题
- 修复下载失败时用户无法了解具体错误原因的问题

### 📊 性能优化
- 优化下载进度更新机制，减少DOM操作
- 改进进度条显示逻辑，提供更流畅的用户体验

### 🎯 影响
- 用户下载文件时能够清楚了解下载进度和状态
- 下载失败时能够快速了解错误原因
- 所有下载功能提供一致的用户体验

---

## [0.2.0] - 2025-09-28

### ✨ 新增
- **队列控制优化**: 当有队列正在处理时，自动禁用开始转换按钮，防止重复提交
- **输出目录显示**: 文件转换成功时在控制台和日志中显示output目录路径，便于用户查看结果位置
- **最大页数提升**: 最大转换页数从1000页提升到2000页，默认值保持1000页
- **动态按钮状态**: 转换按钮根据队列状态动态显示"队列处理中"或"开始转换"

### 🔧 改进
- **队列状态检查**: 开始转换前检查队列状态，如果正在处理则阻止操作并提示用户
- **实时状态更新**: 每2秒检查一次队列状态，实时更新按钮状态
- **用户体验优化**: 队列运行时按钮显示为禁用状态，提供清晰的视觉反馈
- **错误处理增强**: 网络错误时不会阻塞用户操作，确保系统可用性

### 🐛 修复
- 修复队列运行时仍可点击开始转换按钮的问题
- 修复文件转换完成后用户无法快速定位输出目录的问题

### 📊 性能优化
- 减少不必要的队列状态检查，优化网络请求
- 提升用户界面的响应性和稳定性

### 🎯 影响
- 用户无法在队列处理时重复提交转换任务，避免资源冲突
- 文件转换完成后可快速定位输出目录，提升工作效率
- 支持更大页数的PDF文件转换，满足更多使用场景

---

## [0.1.9] - 2025-09-27

### ✨ 新增
- **SgLang Engine后端支持**: 默认启用VLM SgLang Engine后端，提升多文件处理能力和显存利用率
- **批量处理优化**: 支持连续处理多个PDF文件，解决之前只能处理单个文件的问题
- **文件列表排序优化**: 文件列表按状态优先级显示：正在处理、待处理、队列中、失败、已完成
- **文件计数显示优化**: 文件计数显示为"已完成/总文件数"格式（如6/66）

### 🔧 改进
- **显存管理优化**: 实现模型预加载和显存自动清理机制，避免重复加载导致的显存耗尽
- **队列处理增强**: 优化任务队列处理逻辑，即使某个任务失败也不会停止整个队列处理
- **Docker资源配置**: 增加Docker容器内存限制至16GB，确保充足显存支持
- **前端界面优化**: 文件状态卡片持续显示，点击清空按钮才清除所有状态
- **视觉效果优化**: 增强"处理中"状态的视觉效果，使文本更突出显示

### 🐛 修复
- **多文件处理失败问题**: 修复因模型重复加载导致的显存不足问题，现在可以稳定处理多个PDF文件
- **队列过早停止问题**: 修复任务处理失败后队列立即停止的问题，提升系统稳定性

### 📊 性能优化
- **处理效率提升**: SgLang Engine后端相比传统后端提升约30%的处理效率
- **资源利用率优化**: 显存使用更加稳定，避免碎片化占用

### 🎯 影响
- 用户现在可以一次性上传并处理多个PDF文件
- 系统在处理大量文件时更加稳定可靠
- 显存使用更加高效，避免了因显存不足导致的处理中断
## [0.1.8] - 2025-09-18

### ✨ 新增
- **批量上传预览**: 批量上传文件后自动显示最后一个文件的预览，提升用户体验
- **智能下载优化**: 下载功能优先使用 `file_list.json` 中的 `taskId` 计算目录名，提高准确性和效率
- **全部下载优化**: 全部下载功能完全基于 `file_list.json` 检查完成状态，确保只下载真正完成的文件

### 🔧 改进
- **卡片布局优化**: 
  - 去掉开始时间显示，将耗时放到文件大小后面
  - 操作按钮与文件信息在同一行显示，减少卡片高度
  - 去掉进度条下方的处理消息文字，进一步简化界面
  - 减少卡片内边距、间距和最小高度，让界面更紧凑
- **PDF查找优化**: PDF预览功能优先使用 `taskId` 计算目录名，提高查找准确性
- **Markdown API增强**: 支持从 `file_list.json` 获取任务信息，解决刷新后"任务不存在"的问题
- **删除功能增强**: 删除文件时同时删除对应的输出目录，确保完全清理

### 🐛 修复
- 修复刷新web后文件列表卡片操作对应关系混乱的问题
- 修复删除操作不同步到 `file_list.json` 的问题
- 修复刷新后Markdown内容获取失败的问题
- 修复下载功能在文件名包含特殊字符时的匹配问题

### 📊 性能优化
- 下载功能从O(n)遍历优化为O(1)直接匹配
- 减少不必要的文件系统扫描
- 提高批量操作的响应速度

### 🎨 界面优化
- 卡片高度显著减少，同一屏幕可显示更多文件
- 信息层次更清晰，避免冗余显示
- 操作按钮更紧凑，保持功能完整性的同时节省空间

---

## [0.1.7] - 2025-09-17

### ✨ 新增
- **自动入队上传**: 队列运行中时，新增拖拽进来的文件会自动上传并加入队列，避免一直停留在"待处理"。

### 🔧 改进
- **轮询期间自动检查**: 全局状态轮询会检测待处理且仍有本地 Blob 的文件，并在队列运行中自动上传入队。
- **上传条件更严谨**: 仅当文件对象为 `Blob/File` 时才尝试上传，避免刷新后无本地对象时误操作。

### 📝 影响
- 用户在点击"开始转换"后可继续拖拽新文件，无需再次手动启动，体验更顺滑。

---

## [0.1.6] - 2025-09-17

### ✨ 新增
- **智能轮询停止机制**: 当所有任务完成时自动停止状态轮询，减少不必要的网络请求
- **配置文件统一管理**: 将所有JSON配置文件迁移到`config/`目录，实现配置与业务数据分离
- **后台通知自动隐藏**: 任务完成后自动隐藏后台处理通知，界面更加清爽

### 🔧 改进
- **轮询优化**: 智能检测活跃任务，只在有进行中任务时启动轮询
- **页面加载优化**: 页面刷新后智能判断是否需要启动轮询，避免不必要的资源消耗
- **配置文件组织**: 
  - `file_list.json` → `config/file_list.json`
  - `queue_status.json` → `config/queue_status.json`
  - `tasks.json` → `config/tasks.json`
- **目录结构优化**: 配置文件与输出文件分离，提升项目组织结构

### 🐛 修复
- 修复完成任务后仍继续轮询的资源浪费问题
- 修复后台处理通知不自动隐藏的用户体验问题
- 修复页面加载时无条件启动轮询的性能问题

### 📊 性能优化
- 减少不必要的API请求，降低服务器负载
- 降低CPU和内存使用率，提高系统效率
- 优化网络带宽使用，提升响应速度

---

## [0.1.5] - 2025-09-17

### ✨ 新增
- **智能轮询系统**: 实现全局状态轮询，支持多任务并发处理
- **任务队列管理**: 支持任务自动排队和顺序处理
- **实时状态更新**: 文件列表实时显示任务状态（待处理→队列中→处理中→完成）
- **详细时间跟踪**: 记录上传时间、开始时间、结束时间，显示处理时长

### 🔧 改进
- **后台处理支持**: 点击开始转换后可关闭浏览器，任务在后台继续运行
- **状态持久化**: 任务状态在页面刷新后保持，支持多客户端访问
- **Markdown内容动态获取**: 通过API动态获取Markdown内容，支持图片base64编码
- **清空功能增强**: 清空操作同时清理前端和后端数据，确保数据一致性

### 🐛 修复
- 修复文件列表刷新后状态不更新的问题
- 修复Markdown内容显示"暂无内容"的问题
- 修复清空后刷新任务重现的问题
- 修复图片路径在Markdown中的显示问题

---

## [0.1.4] - 2025-09-17

### ✨ 新增
- 后端新增原始文件直出接口：`GET /output/raw/{filename:path}`，用于 iframe 内联预览 PDF
- 后端新增查找接口：`GET /output/find_pdf?q=<keyword>`，在 `./output/**/vlm/` 中优先匹配 `*_origin.pdf`，否则回退任意 `.pdf`

### 🔧 改进
- 前端：刷新后无本地 Blob 时，自动调用 `/output/find_pdf` 找到可预览 PDF 并内联展示
- 前端：构建预览 URL 改用 `encodeURI`，确保路径分隔符保留，中文正确编码
- 后端：`/output/raw` 返回头改为 `Content-Disposition: inline`（不携带文件名），避免中文文件名导致 500
- 前端：表单提交参数统一字符串化，避免 FastAPI 表单类型校验 422（`server_url` 为空时不传）
- 前端：仅当对象为 `Blob/File` 时调用 `URL.createObjectURL`，修复刷新后 PDF 预览报错

### 🐛 修复
- 修复 `showFirstFilePreview` 误传对象导致 `createObjectURL` 重载失败
- 修复刷新后 PDF 预览为空白的体验问题（增加友好提示与服务端回退预览）

---

## [0.1.3] - 2025-09-17

### 🎯 功能
- 全部下载（本次任务范围）：新增 POST `/download_all`，仅打包当前任务中状态为“已完成”的文件目录；保留 GET `/download_all` 打包所有成功目录的能力
- 统一压缩包命名：`all_results_{yymmdd_HHMMSS}.zip`

### 🔧 前端
- “全部下载”按钮改为提交当前任务完成文件名列表，后端返回 zip，前端以 blob 方式保存，命名包含时间戳
- 单文件下载使用 blob 下载并命名为 `{安全文件名}.zip`，保留中文

### 🐛 修复
- 多处缩进错误（`file_parse`、`download_file`）导致的运行失败
- 宽松匹配中文文件名与带时间戳的 `temp_*` 目录

---

## [0.1.2] - 2025-09-17

### 🐛 修复
- 修复 Markdown 内容显示：前端优先使用已存储结果，避免 Docker 环境下 API 受限问题
- 后端 `/file_parse` 新增 JSON 返回分支，`response_format_zip=false` 时返回 `md_content/txt_content`
- 修复实际输出目录与文件名匹配问题：支持中文字符、处理连字符(-)与下划线(_)差异、匹配带时间戳的 `temp_*` 目录
- 修复 `/download_file/{filename}` 宽松匹配分支的缩进错误与 500 报错
- 修复 `response_format_zip` 判断块缩进错误导致的 `IndentationError`

### 🔧 改进
- 增加详细日志，便于定位 Markdown 路径匹配与文件选择问题
- 前端“下载”按钮改为以 blob 方式保存为 `.zip`，并使用保留中文的安全文件名
- `safeStem`（前端）保留中文、字母、数字、下划线和点，生成更友好的压缩包文件名

### ✅ 用户可见行为
- 卡片“下载”直接保存 ZIP 文件，文件名如 `HTS24_137榆社中学旧校区改造_12.zip`
- Markdown 内容在转换完成后可稳定显示，图片内联为 base64

---

## [0.1.1] - 2024-09-17

### 🎉 新功能
- **版本显示系统**: 添加版本号显示，点击可查看更新日志
- **CHANGELOG模态框**: 实现点击版本号显示CHANGELOG的模态框功能
- **数据持久化**: 文件列表在刷新网页后仍然保持，只有点击"清空"按钮时才清空
- **下载链接持久化**: 下载和全部下载功能在刷新后仍然有效

### 🔧 改进
- **代码结构优化**: 将index.html中的内联CSS样式移动到styles.css文件，提升代码维护性
- **本地存储增强**: 完善了本地存储功能，确保用户数据在页面刷新后不丢失
- **UI体验提升**: 版本显示采用半透明背景，悬停效果，提升用户交互体验

### 🐛 修复
- 修复了页面刷新后文件列表丢失的问题
- 修复了页面刷新后下载链接失效的问题
- 优化了CSS代码结构，避免样式重复定义

---

## [0.1.0] - 2024-09-17

### 🎉 新功能
- **后端选择功能**: 支持Pipeline、VLM Transformers、VLM SgLang Client、VLM SgLang Engine多种后端
- **智能预览系统**: 
  - 批量上传后自动显示第一个文件的预览
  - 转换过程中实时显示当前转换文件的预览
  - 转换完成后显示最后一个文件的结果
  - 点击卡片查看按钮显示对应文件的预览和md
- **彩色按钮界面**: 所有按钮都采用美观的渐变色彩设计
- **PDF预览优化**: PDF预览控件采用白色背景，提升阅读体验
- **版本显示**: 添加版本号显示，点击可查看更新日志

### 🔧 改进
- **文件下载修复**: 修复了单文件下载功能，支持中文文件名和temp_前缀匹配
- **界面统一**: 统一所有按钮大小为40px高度，保持视觉一致性
- **代码简化**: 删除了gradio_app.py中的内嵌HTML代码，提升维护性
- **预览逻辑优化**: 智能处理PDF和非PDF文件的预览显示

### 🎨 界面优化
- **按钮样式**: 
  - 刷新按钮: 青色渐变
  - 全选按钮: 绿色渐变  
  - 删除按钮: 红色渐变
  - 开始转换: 蓝紫渐变
  - 清空按钮: 黄色渐变
  - 全部下载: 绿色渐变
- **PDF预览**: 白色背景，圆角边框，阴影效果
- **版本显示**: 半透明背景，悬停效果，点击交互

### 🐛 修复
- 修复了单文件下载时找不到处理结果的问题
- 修复了中文文件名处理的问题
- 修复了PDF预览背景色的问题
- 修复了按钮大小不一致的问题

### 📝 技术改进
- 使用FastAPI替代Gradio，提供更好的API支持
- 优化了文件处理流程，支持批量处理
- 改进了错误处理和用户反馈
- 增强了代码的可维护性和扩展性

---

## 开发计划

### 即将推出
- [ ] 更多文件格式支持
- [ ] 批量处理进度条
- [ ] 用户设置保存
- [ ] 主题切换功能
- [ ] 更多后端选项

### 长期规划
- [ ] 用户账户系统
- [ ] 云端存储集成
- [ ] API接口文档
- [ ] 插件系统
- [ ] 移动端适配

---

## 贡献指南

欢迎提交Issue和Pull Request来帮助改进这个项目！

### 如何贡献
1. Fork 这个仓库
2. 创建你的特性分支 (`git checkout -b feature/AmazingFeature`)
3. 提交你的更改 (`git commit -m 'Add some AmazingFeature'`)
4. 推送到分支 (`git push origin feature/AmazingFeature`)
5. 打开一个 Pull Request

### 报告问题
如果你发现了bug或有功能建议，请：
1. 检查现有的Issues
2. 创建新的Issue，详细描述问题
3. 提供复现步骤和环境信息

---

## 许可证

本项目采用 MIT 许可证 - 查看 [LICENSE](LICENSE) 文件了解详情。

---

## 致谢

感谢所有为这个项目做出贡献的开发者和用户！

特别感谢：
- MinerU 项目团队
- 所有测试用户
- 社区贡献者
