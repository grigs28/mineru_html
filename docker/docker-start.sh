#!/bin/bash
# MinerU Web 单容器部署脚本（开发机/生产机均可；生产约定是开发机构建后 save/load）
# 前置：mineru-base:4.4 已由 docker/mineru-base.Dockerfile 构建（DOCKER_BUILDKIT=0）

set -e
cd "$(dirname "$0")/.."

# docker/.env（0600，不要提交）：控制口令牌 + 会话签名密钥
# MINERU_CONTROL_TOKEN 必须与 Aster /etc/imagehub/agent.env 中的值一致
if [ ! -f docker/.env ]; then
  (umask 077; printf 'MINERU_CONTROL_TOKEN=%s\n' "$(openssl rand -hex 32)" > docker/.env)
elif ! grep -q '^MINERU_CONTROL_TOKEN=' docker/.env; then
  (umask 077; printf 'MINERU_CONTROL_TOKEN=%s\n' "$(openssl rand -hex 32)" >> docker/.env)
fi
if ! grep -q '^MINERU_MAINTENANCE_TOKEN=' docker/.env; then
  (umask 077; printf 'MINERU_MAINTENANCE_TOKEN=%s\n' "$(openssl rand -hex 32)" >> docker/.env)
fi
if ! grep -q '^SESSION_SECRET=' docker/.env; then
  (umask 077; printf 'SESSION_SECRET=%s\n' "$(openssl rand -hex 32)" >> docker/.env)
fi
chmod 600 docker/.env

echo "🛑 停止并移除旧容器..."
docker compose -f docker/compose.yaml down --remove-orphans 2>/dev/null \
  || docker-compose -f docker/compose.yaml down --remove-orphans

echo "🔨 构建定制镜像 mineru-web:latest..."
# 用 DOCKER_BUILDKIT=0：71 环境下 buildkit 容器网络异常，传统 build 走 docker daemon 网络（pip 正常）
DOCKER_BUILDKIT=0 docker build -t mineru-web:latest -f docker/Dockerfile .

echo "🚀 启动容器..."
docker compose -f docker/compose.yaml up -d

echo "⏳ 等待服务初始化（vllm 加载模型可能需要数分钟）..."
sleep 15
docker compose -f docker/compose.yaml ps

echo ""
echo "🌐 Phase 2：外部入口是 Aster OCR 网关 5555；MinerU 业务口仅 127.0.0.1:7860"
echo "🔧 控制口: 127.0.0.1:5557（X-Control-Token）"
echo "📋 日志: docker compose -f docker/compose.yaml logs -f"
echo "🔍 显存: nvidia-smi -l 1"
