#!/usr/bin/env bash
# 在 70 上创建两台按卡 MinerU 容器（需先准备 /etc/mineru/containers.env 与镜像 mineru-web）。
# containers.env 变量：CTRL0/CTRL1（每卡控制令牌）、MAINT（维护令牌）、SESSION（会话密钥）
set -euo pipefail
source /etc/mineru/containers.env
IMAGE="${MINERU_IMAGE:-mineru-web:1.2.66}"

run_card() {
  local name=$1 gpu=$2 apiport=$3 ctlport=$4 idx=$5 ctrl=$6
  docker rm -f "$name" >/dev/null 2>&1 || true
  docker run -d --name "$name" --restart unless-stopped \
    --gpus "\"device=$gpu\"" \
    --ipc=host --shm-size=32g --memory=24g --cpus=4 \
    -p "127.0.0.1:${apiport}:7860" -p "127.0.0.1:${ctlport}:7861" \
    -v "/opt/mineru/web_mineru-${idx}/output:/app/output" \
    -v "/opt/mineru/web_mineru-${idx}/config:/app/config" \
    -e MINERU_MODEL_SOURCE=local -e MINERU_MODEL_SMALL_BACKEND=onnx -e MINERU_MODEL_ONNX_DEVICE=cpu \
    -e MINERU_MODEL_VLM_ENGINE=vllm -e MINERU_DEVICE_MODE=cuda:0 \
    -e MINERU_CONTROL_AUTO_LOAD=0 -e MINERU_HEADLESS=1 -e MINERU_CONTROL_UNLOAD_MODE=shutdown \
    -e MINERU_CONTROL_TOKEN="$ctrl" -e MINERU_MAINTENANCE_TOKEN="$MAINT" \
    -e SESSION_SECRET="$SESSION" -e YZ_APP_ID=15 -e TZ=Asia/Shanghai \
    --health-cmd "curl -f http://localhost:7860/api/version || exit 1" \
    --health-interval 30s --health-timeout 10s --health-start-period 240s --health-retries 3 \
    "$IMAGE" >/dev/null
}

run_card mineru-web-0 0 27860 27861 0 "$CTRL0"
run_card mineru-web-1 1 27862 27863 1 "$CTRL1"
echo "started mineru-web-0 (gpu0, 27860/27861) and mineru-web-1 (gpu1, 27862/27863)"
