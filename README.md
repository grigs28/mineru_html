# MinerU Web 界面（定制版）

基于 [Opendatalab MinerU](https://github.com/opendatalab/MinerU) 的 Web 封装，提供 PDF/图片文档转 Markdown 服务。

> **v1.0.x**：升级 **MinerU 4.4.4**（vllm 0.30）；小模型 ONNX CPU + VLM vLLM；单容器部署；yz-login 统一登录；UI/API 双道并发；本机回环控制口接入 Aster 调度。

- 后端：FastAPI + **mineru 4.4.4** + vllm 0.30（VLM 推理）
- 前端：纯 HTML/CSS/JS（marked + KaTeX）
- 默认端口：**5555**（对外，Phase 2 由 Aster OCR 网关接管）；控制口 **127.0.0.1:5557**（仅本机 Agent）

## 🚀 快速部署（Docker）

### 两段构建（必须 `DOCKER_BUILDKIT=0`）

```bash
git clone https://github.com/grigs28/mineru_html.git
cd mineru_html

# 1) 基础镜像（首次；mineru 4.4.4 + vllm 0.30 + ONNX 小模型 + VLM 模型，体积大、耗时主要在模型下载）
DOCKER_BUILDKIT=0 docker build -t mineru-base:4.4 -f docker/mineru-base.Dockerfile .

# 2) 定制镜像（叠加本仓库 FastAPI 后端 + 静态前端）
DOCKER_BUILDKIT=0 docker build -t mineru-web:latest -f docker/Dockerfile .

# 3) 启动单容器（首次会由 docker-start.sh 生成 docker/.env 控制口令牌）
docker compose -f docker/compose.yaml up -d
```

访问 **http://\<server_ip\>:5555** （界面显示版本号（由 /api/version 动态读取））

> 一键脚本：`bash docker/docker-start.sh`（生成令牌 + 停旧 + 构建 + 启动）

### OCR 控制面（v0.10.x，Aster 中心调度）

仅绑定本机回环，不对外：

```bash
curl -H "X-Control-Token: $MINERU_CONTROL_TOKEN" http://127.0.0.1:5557/control/health
curl -X POST -H "X-Control-Token: $MINERU_CONTROL_TOKEN" http://127.0.0.1:5557/control/unload
curl -X POST -H "X-Control-Token: $MINERU_CONTROL_TOKEN" http://127.0.0.1:5557/control/load
```

令牌写入 `docker/.env`（0600，不提交）；Aster 侧使用同一个值。`MINERU_CONTROL_AUTO_LOAD` 默认 `0`（严格让卡，只认 `/control/load`）；严格模式下容器启动**不预加载**，模型只由网关拿到租约后加载。只有显式设为 `1/true/yes/on` 才允许首个业务请求自动加载。详细契约见 `/opt/vLLM/ImageHub/docs/OCR-MinerU接入改造要求-2026-12-11.md`。

### 前置要求
- NVIDIA GPU（Volta 架构及以上，≥8GB 显存，推荐 RTX 3090 24GB）
- Docker + nvidia container toolkit
- 构建必须 `DOCKER_BUILDKIT=0`（构建注意事项见 `docker/README.md`）

## 📁 项目结构

```
mineru_html/
├── gradio_app.py            # FastAPI 主应用（路由 + click 入口）
├── src/                     # 后端模块：task/ · file/ · utils/
├── static/                  # 前端：index.html + js/{app,api,utils}.js + css/
├── config/                  # 文件列表持久化（file_list.json）
├── docker/                  # docker 化（v0.7.0 起）
│   ├── Dockerfile           # 定制镜像（FROM mineru-base:4.4）
│   ├── mineru-base.Dockerfile  # 基础镜像（mineru 4.4.4 + vllm 0.30 + 模型）
│   ├── compose.yaml         # 单容器编排（127.0.0.1:7860 + 5557 控制口, nvidia, ipc/shm）
│   ├── docker-start.sh      # 部署脚本
│   └── README.md            # docker 详细说明
├── docs/                    # 文档（API调用说明.md 等）
├── CHANGELOG.md             # 更新日志（版本号单一来源）
└── NOTICE                   # 第三方组件声明
```

## ✨ 主要功能

- **统一登录**：yz-login ticket 回调（应用 ID 15），只锁 UI 页面，**外部 API 调用零影响**
- **双道并发转换**：UI / 外部 API 各占 2 个 GPU 槽位（总 4 并发），任一任务完成即取下一个；吞吐较串行 +41%
- **多文件批量转换**：PDF/图片 → Markdown，队列 FIFO
- **VLM 引擎**：固定 vlm-engine（vllm），OCR + 数学公式（KaTeX）+ 表格识别
- **实时状态**：待处理 / 队列中 / 处理中(进度) / 已完成 / 失败（含真实错误信息）；header 队列状态徽章（转换中/待启动/空闲/已暂停）
- **任务来源徽章**：🖥️ UI / 🔗 API 一眼分辨浏览器上传与外部程序调用
- **预览**：点击文件列表任务卡片 → 左侧 PDF 预览（产物 layout PDF）+ 右侧 Markdown rendering / Markdown text / 输出文件
- **下载**：单文件 / 全部 ZIP 打包；**API 直接获取 ZIP**（`/api/download_zip`）
- **文件名兼容**：外部调用方 URL 编码文件名自动解码（防 Errno 36），超长名中间截断显示
- **后台处理**：可关闭浏览器，服务端继续处理
- **状态持久化**：文件列表刷新页面 / 多客户端共享

## 🔌 API 速查

完整文档见 `docs/MinerU API调用说明.md`，交互式文档 `/docs`（Swagger）、`/redoc`。

```bash
# 上传（自动创建任务并入队；可选 source=ui 标记来源，默认 api）
curl -F "files=@xxx.pdf" http://<ip>:5555/api/upload_with_progress

# 轮询任务状态
curl http://<ip>:5555/api/task/{task_id}

# 队列状态（含双道占用 lane_processing）
curl http://<ip>:5555/api/queue/status

# 获取 Markdown 结果
curl http://<ip>:5555/api/task/{task_id}/markdown

# 直接获取 ZIP（v0.7.1 新增，同步一次请求拿到）
curl -o result.zip "http://<ip>:5555/api/download_zip?task_id={task_id}"
#   ?files=a.pdf,b.pdf  按文件名
#   无参                全部已完成文件
```

## 🔧 关键约定

- **版本单一来源**：`CHANGELOG.md`（`/api/version` 动态读取，同时返回 `mineru_version`）
- **后端固定 vlm-engine**：4.x 走 `mineru.parser.parse_async(tier=standard)` + vLLM；3.4.5 兼容路径仍可用 `preload_vlm_model()`
- **docker 构建四坑**：`DOCKER_BUILDKIT=0` / 容器内是 `python3` / apt 步骤允许失败跳过 / 文件后缀无点比较（详见 `CLAUDE.md`）
- **GPU 并发**：双道各 2 槽位（`ui_slots`/`api_slots`），vllm 预分配显存，启动前必须停止其他占显存容器
- **Phase 2 端口**：5555 由 Aster OCR 网关监听；MinerU 业务口只绑 `127.0.0.1:7860`，控制口 `127.0.0.1:5557`

## 📝 开发

```bash
# 本地调试（无 mineru 时走降级模式，仍可起服务做前端/路由调试）
python run_gradio.py --enable-sglang-engine --host 0.0.0.0 --port 7860

# 测试
python -m pytest tests/ -v
```

更多架构与约定见 `CLAUDE.md`，版本历史见 `CHANGELOG.md` 与 `RELEASE_vX.Y.Z.md`。

## 📄 许可证

见 `NOTICE`（含 MinerU / vLLM / FastAPI / 前端库等第三方组件声明）。

---

**当前版本**：见 CHANGELOG.md（MinerU 4.4.4 · vLLM 0.30.0）
