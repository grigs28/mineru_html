# mineru-base:4.4 基础镜像构建文件（MinerU 4.4.4）
# 来源：上游 MinerU 4.4.4 docker/china/Dockerfile（国内 daocloud + 阿里云 pip + modelscope 模型源）
# 构建命令（项目根目录）：
#   DOCKER_BUILDKIT=0 docker build -t mineru-base:4.4 -f docker/mineru-base.Dockerfile .
#
# 与 3.4 的差异：
#   - mineru 4.4.4 + vllm 0.30.0（CUDA 13.0）
#   - 小模型用 ONNX CPU（model.small_backend=onnx），VLM 用 vLLM；
#     这样 /control/unload 后 GPU 只剩 vLLM 引擎的 CUDA 上下文，满足 <1GiB。
#   - 模型包为 MinerU-4 的 ONNX + VLM，需重新下载。

# daocloud 的 vllm 0.30.0 返回 unauthorized；开发机可直连 Docker Hub
FROM vllm/vllm-openai:v0.30.0

# 可选：为构建网络注入额外 CA（开发机出口经 TLS 代理拦截时，
# 用 --build-arg EXTRA_CA_CERT_B64=$(base64 -w0 /path/to/ca.crt) 传入；
# 普通直连环境不传即可）
ARG EXTRA_CA_CERT_B64=""
RUN if [ -n "$EXTRA_CA_CERT_B64" ]; then \
        echo "$EXTRA_CA_CERT_B64" | base64 -d > /usr/local/share/ca-certificates/extra-build-ca.crt && \
        update-ca-certificates ; \
    fi
ENV SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt \
    CURL_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt

# 中文字体 / opencv（与 3.4 一致，apt 失败不阻断；vlm-engine 不依赖）
RUN sed -i 's|http://archive.ubuntu.com|http://mirrors.aliyun.com|g; s|http://security.ubuntu.com|http://mirrors.aliyun.com|g' /etc/apt/sources.list && \
    rm -f /etc/apt/sources.list.d/cuda-ubuntu2204-x86_64.list /etc/apt/sources.list.d/deadsnakes-ubuntu-ppa-jammy.list && \
    (apt-get update && apt-get install -y --no-install-recommends fonts-noto-core fonts-noto-cjk fontconfig libgl1 && fc-cache -fv) || \
    echo "WARN: apt 装包失败（容器内 apt DNS 异常），已跳过" ; \
    rm -rf /var/lib/apt/lists/* 2>/dev/null ; true

# 安装 mineru 4.4.4（锁精确版本，避免上游 4.x 快速迭代影响）
# 注意：阿里云镜像源滞后（只同步到 4.4.3），4.4.4 需回源 pypi.org；
# --cert 指向系统 CA 包，确保经 TLS 代理的环境也能校验
RUN python3 -m pip install -U 'mineru[torch]==4.4.4' \
        -i https://pypi.org/simple \
        --extra-index-url https://mirrors.aliyun.com/pypi/simple \
        --cert /etc/ssl/certs/ca-certificates.crt --break-system-packages && \
    python3 -m pip cache purge

# 构建期下载与运行期选择保持一致：ONNX 小模型（CPU）+ vLLM VLM
ENV MINERU_MODEL_SMALL_BACKEND=onnx \
    MINERU_MODEL_ONNX_DEVICE=cpu \
    MINERU_MODEL_VLM_ENGINE=vllm

RUN /bin/bash -c "mineru-kit models download --tier standard --small-backend onnx --vlm-engine vllm -s modelscope"

# 入口：注入 MINERU_MODEL_SOURCE=local 后执行后续命令
ENTRYPOINT ["/bin/bash", "-c", "export MINERU_MODEL_SOURCE=local && exec \"$@\"", "--"]
