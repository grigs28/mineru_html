# Docker 部署说明

本目录用于 MinerU Web（定制版）的容器化部署。**单容器、in-process vlm-engine（vllm）**，前后端同容器运行。

## 文件说明

| 文件 | 作用 |
|------|------|
| `mineru-base.Dockerfile` | 构建基础镜像 `mineru-base:4.4`（MinerU 4.4.4 + vLLM 0.30 + ONNX 小模型 + VLM，模型已内置）。一次性、耗时主要在模型下载 |
| `Dockerfile` | 构建定制镜像 `mineru-web:latest`，`FROM mineru-base:4.4` 叠加本仓库 FastAPI 后端 + 静态前端 |
| `compose.yaml` | 单容器编排（nvidia GPU、ipc/shm、output+config 卷；业务口 127.0.0.1:7860、控制口 127.0.0.1:5557） |
| `docker-start.sh` | 停旧→构建→启动（自动生成 docker/.env 的控制令牌与 SESSION_SECRET） |

## 构建链（两段）

```bash
# 1) 基础镜像（首次，慢：下载模型数 GB）
#    必须 DOCKER_BUILDKIT=0（buildkit 容器不继承 daemon DNS）；经 TLS 代理的环境再传 CA：
#    --build-arg EXTRA_CA_CERT_B64="$(base64 -w0 /path/to/ca.crt)"
DOCKER_BUILDKIT=0 docker build -t mineru-base:4.4 -f docker/mineru-base.Dockerfile .

# 2) 定制镜像（快：仅叠加本仓库代码 + web 依赖）
DOCKER_BUILDKIT=0 docker build -t mineru-web:1.0.0 -f docker/Dockerfile .
```

生产约定：在开发机构建 `mineru-web:<version>`，`docker save` 后传到 71 `docker load`，不在 71 构建。

## 启动

```bash
bash docker/docker-start.sh
# 或
docker compose -f docker/compose.yaml up -d
```

## 与官方的差异

官方 `mineru-gradio` 入口是 **Gradio 库原生 UI**（运行时渲染，无静态 HTML）。本定制版用 **FastAPI + 纯 HTML 前端** 替代它，故容器启动命令为 `python gradio_app.py` 而非 `mineru-gradio`。后端固定 `vlm-engine`。

## 关键约束

- **单 GPU 互斥**：vllm 预分配显存，启动前必须停止其他占显存的容器（如旧 `mineru-gradio`）。
- **CUDA 版本**：基础镜像基于 vllm 0.30 / CUDA 13.0，71 驱动需支持；驱动不兼容时考虑 vllm 0.29-cu129 变体（需改基础镜像 FROM 并重下模型）。
- **卷**：`/opt/mineru/web_mineru/output` 与 `/opt/mineru/web_mineru/config` 需在宿主预先创建（`config` 内放初始 `file_list.json`，可为 `[]`）。
