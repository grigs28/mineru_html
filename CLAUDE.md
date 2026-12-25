# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 项目简介

MinerU Web 界面（Docker 版）—— 基于 **FastAPI** 的 PDF/图片文档转 Markdown 服务，是 Opendatalab [MinerU](https://github.com/opendatalab/MinerU) 的定制 Web 封装，支持 OCR、公式识别（KaTeX）、表格识别、多文件批量队列处理。当前版本见 `CHANGELOG.md`（最新 v1.1.2，基于 MinerU 4.4.4；支持 headless 引擎模式）。

**端口有两层**：应用默认监听 **7860**（`--port` 默认值）；v1.0.0 Phase 2 起 `docker/compose.yaml` 把宿主 **127.0.0.1:7860** 映射到容器 **7860**，外部统一走 Aster OCR 网关 `0.0.0.0:5555`，所以 README 与 `docs/MinerU API调用说明.md` 里的示例用 5555 是网关地址，本地直接运行仍是 7860。v0.10.0 起另有一个**仅本机回环**的控制口：宿主 `127.0.0.1:5557 → 容器 7861`，只给 Aster Agent 调用（原计划的 5556 在 71 被 ragflow-server 占用）。

## 常用命令

### 运行服务（本地）
```bash
# 推荐入口（自动修复 sys.path，避免 ModuleNotFoundError: No module named 'src'）
python run_gradio.py --enable-sglang-engine --host 0.0.0.0 --port 7860

# 单 GPU 环境（设置显存/设备环境变量）
bash tests/start_with_sglang.sh   # ⚠️ sglang 时代遗留脚本，已失效：会 cd 到 tests/ 再执行 run_gradio.py（文件不在该目录），且传入未知参数 --enable-api；优先直接用上面的 run_gradio.py

# 直接运行（等价，但需注意工作目录与 PYTHONPATH）
python gradio_app.py --host 0.0.0.0 --port 7860
```
启动后访问 `http://localhost:7860`，交互式 API 文档在 `/docs`（Swagger）与 `/redoc`。

### Docker（v1.0.0 起：MinerU 4.4.4 单容器）
docker 相关文件集中在 `docker/` 目录（`Dockerfile`、`mineru-base.Dockerfile`、`compose.yaml`、`docker-start.sh`）。
```bash
# 两段构建（必须 DOCKER_BUILDKIT=0：71 环境 buildkit 容器 apt/python DNS 异常，传统 build 走 daemon 网络正常）
# 出口经 TLS 代理时，base 再加 --build-arg EXTRA_CA_CERT_B64="$(base64 -w0 /path/to/ca.crt)"
DOCKER_BUILDKIT=0 docker build -t mineru-base:4.4 -f docker/mineru-base.Dockerfile .  # 基础镜像(mineru4.4.4+vllm0.30+模型)
DOCKER_BUILDKIT=0 docker build -t mineru-web:latest  -f docker/Dockerfile .            # 定制镜像(叠加本仓库代码)
docker compose -f docker/compose.yaml up -d        # 启动单容器
docker compose -f docker/compose.yaml logs -f      # 日志
bash docker/docker-start.sh                        # 一键停旧+构建+启动
```

### 测试
```bash
python -m pytest tests/ -v           # 跑全部测试
python tests/test_refactoring.py     # 单独运行某个测试脚本（也可直接 python 执行）
```
`tests/` 下为 pytest 风格的 `test_xxx` 函数；仓库无 pytest 配置文件，也支持直接 `python` 执行。

测试注意：
- `tests/test_refactoring.py` 会临时覆写 **git 跟踪的** `config/file_list.json`（先备份、测完还原）；进程被中断时会留下脏数据，跑完请检查 `git status config/file_list.json`。
- `tests/test_js_separation.py` 硬编码绝对路径 `/opt/webapp/mineru_html`，并引用不存在的 `static/index_new.html`，换目录或重构后可能失败。
- `tests/test_concurrency.py` 会 stub 掉 `sync_task_to_file_list`，不写 `config/file_list.json`。

### 关键 CLI 参数（`gradio_app.py` 的 click 入口）
- `--enable-sglang-engine`（默认 True）：启用 VLM 引擎预加载的 bool 开关；名称是历史遗留，4.x 内部走 `tier=standard` + vLLM，不再是 SgLang
- `--max-convert-pages`（默认 1000）：单 PDF 最大转换页数
- `--host` / `--port`（默认 `0.0.0.0` / `7860`）

## 架构总览

### 入口与命名陷阱
- **`gradio_app.py`（约 1860 行）是唯一真正的运行入口**，但它用的是 FastAPI + uvicorn，**不是 Gradio**——名字是历史遗留。该文件内 `app = FastAPI(...)`、`@click.command` 的 `main()` 末尾 `uvicorn.run(app, ...)`。
- `run_gradio.py` 只是把项目根目录插入 `sys.path` 后调用 `gradio_app.main()`，用来规避 `src` 包导入问题。
- `fast_api.py`、`client.py`、`common.py` 是 **早期/参考实现或 MinerU 源码的本地修改副本**，直接 `from mineru...` 硬依赖 MinerU，**不是运行入口**；`gradio_app.py.sample` 是改造前的原始模板。改功能时不要误改这几个文件。
- `vlm_sglang_server.py` 是 **sglang 时代的 4 行残留**（`from ..model.vlm_sglang_model.server import main`，该相对包已不存在），v0.7.0 移除 sglang 后端后已废弃，不是运行入口。
- `fix_imports.py`、`extract_js.py`、`models_download.py` 是 **一次性维护脚本**（修导入、从 HTML 抽 JS、下载模型），非常驻运行代码。

### MinerU 依赖是可选的（优雅降级）
`gradio_app.py` 与 `src/file/pdf_processor.py` 通过 `try/except ImportError` 包裹 `from mineru...` 导入，设全局标志 `MINERU_AVAILABLE`。**无 MinerU 时服务仍能启动**（走简化替代函数），便于在无 GPU/无 MinerU 环境下做前端与路由调试。v0.7.0 起 mineru 3.x 已内置在 `mineru-base` 基础镜像中，**不再从宿主挂载 MinerU CLI**（旧 sglang 时代 `/opt/mineru/web_mineru/cli → 容器 mineru/cli` 的挂载已废弃，compose.yaml 中无此 volume）。
改 MinerU 相关逻辑时，**两处导入与降级分支都要同步**（入口处 + `pdf_processor.py`）。

### 后端引擎（v1.0.0 起 MinerU 4.4.4）
- **4.x 解析**：`mineru.parser.parse_async(tier="standard", ocr_mode=...)`；小模型 ONNX CPU，VLM 用 vLLM。`ParseResult.save(FileBasedDataWriter)` 写出 `markdown.md` / `middle_json.json` / `structured_content.json` + 素材，`pdf_processor` 把 `markdown.md` 重命名为 `<file_name>.md` 以兼容原有下载/预览。
- **控制面 backend**：`create_mineru_backend()` 按 mineru 主版本选择。3.4.5 用 `MinerU345Backend`（`preload_vlm_model` / `vlm-async-engine`）；4.x 用 `MinerU444Backend`（`get_vlm_predictor`/`ModelSingleton` 预加载，sleep/wake 优先，`shutdown_cached_models` 兜底）。
- **3.4.5 兼容路径**：`gradio_app.py` / `pdf_processor.py` 版本感知导入，旧镜像仍可启动；旧的 `vlm-engine` / `preload_vlm_model` 说明仅适用于 3.x 镜像。
- CLI 参数 `--enable-sglang-engine` 保留作启用预加载的 bool 开关，向后兼容现有脚本/compose。

### OCR 控制面（v0.10.0，Aster 中心调度）
- 控制口只发布到宿主 `127.0.0.1:5557 → 容器 7861`（容器内进程监听 `0.0.0.0:7861`，否则 Docker 映射不通；5556 在 71 被 ragflow-server 占用）；业务口在 Phase 2 只绑宿主 `127.0.0.1:7860`，对外 5555 由 Aster 网关监听。
- `src/control/service.py` 是状态机：`/control/health` 只读缓存、快速返回；`unload` 前先 drain，`active_requests > 0` 或 `waiting_requests > 0` 返回 `409 busy`；同步 60s 内完成返回 200，否则 202 `unloading`。`active_requests` 在 `parse_pdf()` 统一计数，`waiting_requests` 来自 `TaskManager.count_waiting()`。
- `src/control/mineru_backend.py`：优先 vLLM `sleep(level=1)`（引擎创建时必须 `enable_sleep_mode=True`，`gradio_app.main()` 已设置）；sleep 后显存仍 ≥1 GiB 自动降级 `shutdown_cached_models()`，EngineCore 退出后再返回。`/control/load` 用 `wake_up()` 或重新 preload，返回 `load_ms`。
- `src/control/gpu.py`：用 NVML 统计 OCR 引擎自身显存。容器内 `/proc/<pid>/status` 的 `NSpid` 只显示容器 PID，无法映射宿主机 PID，因此用“首次测量时最大的 GPU 进程”作为 EngineCore 指纹：启动/加载时记录、sleep 后继续读残留、shutdown 后归零；NVML 查询失败返回 `None`（fail closed），不会当成 0 MB。
- 令牌：环境变量 `MINERU_CONTROL_TOKEN`，请求头 `X-Control-Token`；未配置时控制口不启动（fail closed）。`docker/docker-start.sh` 首次在 `docker/.env` 自动生成（0600，不要提交）；Aster 把同一值写入 `/etc/imagehub/agent.env`。
- `MINERU_HEADLESS`（v1.1.0，默认 `0`）：设为 `1/true/yes/on` 时不挂载 `static/`、`GET /` 返回 `404 {"ok":false,"error":"ui_disabled"}`，只保留 API 与控制口；生产 UI 在 08，健康检查统一打 `/api/version`。
- `MINERU_CONTROL_AUTO_LOAD`（v0.10.4，**默认 `0` 严格让卡**）：未加载期间业务请求失败，只接受带令牌的 `/control/load`；只有显式设为 `1/true/yes/on` 才保留阶段一的“首个业务请求自动加载”兜底，启动时会告警。**v0.10.5 起严格模式下 `main()` 启动不预加载**，模型只由网关拿到租约后经 `/control/load` 加载。
- `/file_parse`（v0.10.7）：`output_dir` 表单值被忽略，每次请求在 `MINERU_FILE_PARSE_OUTPUT_ROOT`（默认 `./output`）下创建独立 `file_parse_<uuid>` 子目录；`parse_method` 白名单；临时文件 uuid；图片 base64 读取限制在输出目录内。
- 4.x 升级后按同一控制契约复验；4.4.4 仍读取 `MINERU_VIRTUAL_VRAM_SIZE`（compose 未设置时按实际 GPU 自动探测）；小模型用 ONNX CPU，卸载后 GPU 只剩 vLLM 的 CUDA 上下文。

### 任务与状态（两层）
1. **任务状态（内存）**：`TaskManager`（`src/task/manager.py`）单例，持有 `tasks: Dict[task_id, TaskInfo]` 与 `queue_status`。状态机 `PENDING → QUEUED → PROCESSING → COMPLETED | FAILED`；队列 `QueueStatus(IDLE/RUNNING/PAUSED)`。**v0.9.2 起双道并发**：UI/API 各 2（`_worker(lane)` 每道 2 个，`ui_slots`/`api_slots` 各 Semaphore(2)，总并发 4）；任务来源 `TaskInfo.origin`（UI 上传带 `source=ui`，默认 api）；`_pick_next_task(lane)` 按道原子取任务，任一任务完成即取下一个；`/file_parse` 走 api_slots。**任务状态不持久化**，重启即丢失。
   - **工人标志陷阱（v0.9.6）**：`_workers_started` 为 True 时不会再拉起工人。停止/清空队列必须走 `stop_queue()`（会重置该标志）；若像旧 `clear_all` 那样直接置 `IDLE`，工人退出后标志残留，后续任务永远 `QUEUED` 空转。
2. **文件列表（持久化）**：`src/file/manager.py` 把文件列表写入 `config/file_list.json`（`threading.Lock` 线程安全），保证刷新页面 / 多客户端共享同一文件列表。该 JSON 是运行时数据，已纳入 git 跟踪。

### 模块拆分（v0.6.0 重构，v0.9.1 增补 auth）
```
src/task/   models.py(TaskStatus/QueueStatus/TaskInfo) · manager.py(TaskManager) · processor.py(后台处理)
src/file/   manager.py(文件列表持久化) · handler.py(文件名清洗/base64/Markdown 内容加载) · pdf_processor.py(parse_pdf/to_pdf)
src/utils/  vram.py(显存清理与可用性检查，≥1.5GB 才处理) · helpers.py(_ensure_output_dir)
src/auth.py yz-login ticket 验票 + HMAC 签名会话 Cookie（v0.9.1，标准库实现，无新增依赖）
src/control/ service.py(控制状态机/计数/load-unload) · mineru_backend.py(3.4.5 + 4.x 后端，sleep/wake + shutdown 兜底) · gpu.py(EngineCore 显存指纹) · app.py(回环控制口，v0.10.0 起)
```
新增任务相关功能优先落到 `src/task/`，文件操作落到 `src/file/`，认证相关落到 `src/auth.py`，控制面落到 `src/control/`，`gradio_app.py` 只保留路由层。`CHANGELOG.md` 显示该重构把原 2269 行单体拆成了 9 个模块（auth、control 为后加）。

### 前端（纯 HTML/CSS/JS，无构建工具）
`static/index.html` 引用三个自研 JS 类（v0.6.1 从内联代码分离）：
- `app.js` → `MinerUApp`：主应用逻辑（上传、队列、状态更新、下载、预览）
- `api.js` → `MinerUAPI`：所有后端 HTTP 调用封装
- `utils.js` → `MinerUUtils`：格式化、防抖节流等工具函数
- 第三方：`marked.min.js`（Markdown）、`katex.min.js` + `auto-render.min.js`（公式）、`jszip.min.js`（ZIP 打包）
改前端时按职责分到对应文件，不要把逻辑塞回 `index.html`。

## API 路由速查
路由全部定义在 `gradio_app.py`。主要分组：
- 文档转换：`POST /file_parse`、`POST /convert_to_pdf`
- 任务/队列：`POST /api/upload_with_progress`、`GET /api/tasks`、`GET /api/task/{id}`（v0.10.3 起含 `waiting`/`queued`/`queue_position`）、`GET /api/task/{id}/markdown`、`POST /api/queue/start|stop`、`GET /api/queue/status`、`POST /api/start_background_processing`
- 文件列表：`GET|POST /api/file_list`、`POST /api/remove_file`、`POST /api/clear_all`
- 下载：`GET /download_file/{name}`、`GET /api/download_zip`（同步 ZIP，推荐给 API 调用方）、`GET|POST /download_all`、`POST /download_all_with_progress`、`GET /download_progress/{task_id}`
- 输出：`GET /list_output_files`、`POST /delete_output_files`、`GET /output/raw/{path}`、`GET /output/find_pdf`
- 认证（v0.9.1）：`GET /`（带 `?ticket` 时验票，v0.9.3）、`GET /callback`、`GET /logout`、`GET /api/auth/me`（yz-login ticket 回调，**只锁 `GET /` UI 页面，API 全放行**；`src/auth.py` HMAC 签名 Cookie，`SESSION_SECRET`/`YZ_APP_ID` 环境变量，TTL 12h）
- 控制面（v0.10.0，**仅本机回环** `127.0.0.1:5557`；原计划 5556 在 71 被 ragflow-server 占用）：`GET /control/health`、`POST /control/unload`、`POST /control/load`、`GET /control/status`；统一 `X-Control-Token` 鉴权，busy → 409，unload 同步 200/超时 202
- 元信息：`GET /api/version`、`GET /api/backend_options`、`GET /CHANGELOG.md`
完整参数与示例见 `docs/MinerU API调用说明.md`（文档示例的 `192.168.0.71:5555` 是 docker 部署的宿主地址；本地直接运行用 `127.0.0.1:7860`）。

## 关键约定与陷阱
- **无 lint / type-check 配置**；代码风格以现有文件为准（中文注释 + loguru 日志）。
- **依赖分两层**：`requirements.txt` 只列 Web 层（fastapi/uvicorn/python-multipart/loguru/click），mineru 4.4.4、vllm 0.30、torch 由 `mineru-base:4.4` 基础镜像提供；本地无 mineru 时走降级模式。
- **版本单一来源**：项目版本只在 `CHANGELOG.md` 维护（首条 `## [x.y.z]`）；`gradio_app.py` 的 `_project_version()` 统一读取，FastAPI `version=` 与 `/api/version` 都用它，**不要在代码里硬编码版本号**。`/api/version` 另返回 `mineru_version`（从 `mineru.version.__version__` 读）。前端 `index.html` 版本文本是占位"加载中…"，由 app.js 启动时从 `/api/version` 填充。
- **docker 构建四坑**：①必须 `DOCKER_BUILDKIT=0`；②容器只有 `python3`（CMD 用 python3）；③apt 步骤用 `|| true` 允许失败（容器内 apt http method DNS 异常，python/pip 正常，vlm-engine 不依赖 libgl/fonts）；④4.x 文件类型用 `mineru.filetypes` 常量（无点），检查用 `suffix.lower().lstrip(".")`。
- Dockerfile `COPY` 了 `gradio_app.py`、`src/`、`static/`、`config/`、`CHANGELOG.md`——**新增顶层 `.py` 入口或资源需同步更新 docker/Dockerfile 与 docker/compose.yaml**。
- 全局用户指令要求：项目有修改时同步更新 `NOTICE` 文件（v0.7.0 起已建，记录 mineru/vllm 等第三方组件）。
- 显存敏感：单 GPU 互斥（vllm 预分配），启动前必须停其他占显存容器；4.x 小模型 ONNX CPU，VLM vLLM；容器内存限 24G，`ipc: host` + `shm_size: 32gb`。
- 任何对外发布/版本变更，参考现有 `RELEASE_vX.Y.Z.md` 与 `CHANGELOG.md` 的格式续写。
- **`QWEN.md` 内容已过时**（仍描述 v0.7.0 前的多后端 Pipeline/VLM Transformers/VLM SgLang 架构），以本文件（CLAUDE.md）与 CHANGELOG.md 为准；改架构时如保留 QWEN.md 需同步更新。
- `docs/` 下多份分析文档（`vlm_sglang_engine_scheduling.md`、`model_loading_analysis.md` 等）写于 sglang 时代，引用前注意时效；`docker/README.md` 里 “`FROM mineru:latest`” 与实际 `FROM mineru-base:4.4` 不一致，以 Dockerfile 为准。
- `config/file_list.json` 是 git 跟踪的运行时数据：本地跑服务/测试会改写它，提交前先确认 `git diff`，不要把手头的调试文件列表当成代码变更提交。

### MinerU 独立 UI（v1.2.0，08:5560）
- 代码在 `mineru_ui/`（`app.py` + `static/`），不依赖 mineru 包；FastAPI 代理 71 API（默认 `http://192.168.0.71:5555`，经 Aster 网关）
- 构建：`DOCKER_BUILDKIT=0 docker build -t mineru-ui:1.0.39 --build-arg EXTRA_CA_CERT_B64="$(base64 -w0 /etc/pki/ca-trust/source/anchors/tproxy-ca.crt)" -f mineru_ui/Dockerfile mineru_ui`
- 运行（08）：`docker run -d --name mineru-ui --restart unless-stopped -p 0.0.0.0:5560:5560 -v /opt/mineru-ui/data:/app/data -e MINERU_API_URL=http://192.168.0.71:5555 mineru-ui:1.0.39`
- 数据：`/app/data/tasks.json` + `uploads/`（源文件）；**不带鉴权**，生产需在 08 侧接 SSO/反向代理
- 功能：三栏（队列/PDF/Markdown+JSON），按 `structured_content.json` 块级联动；上传超时 320s 与网关租约对齐
