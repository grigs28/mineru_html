# MinerU Web 定制镜像（v1.0.0 / MinerU 4.4.4）
# 基于 mineru-base:4.4（mineru 4.4.4 + vllm 0.30 + ONNX CPU 小模型 + VLM 模型），
# 叠加本仓库的 FastAPI 后端（gradio_app.py + src/）与纯 HTML 静态前端（static/）。
# 4.x 通过 mineru.parser SDK + vLLM 引擎；控制面契约不变（5557 / control unload/load）。
# 基础镜像是本地构建的 mineru-base:4.4（Dockerfile 固定 vllm 0.30 + mineru 4.4.4）；
# 本仓库不使用 registry digest，构建链固定为“先 base 后 web”，避免本地重建时 tag 失效。
FROM mineru-base:4.4

WORKDIR /app

# 复制本仓库定制代码（build context 为项目根）
COPY gradio_app.py /app/
COPY src/ /app/src/
COPY static/ /app/static/
COPY config/ /app/config/
# CHANGELOG.md 是项目版本号单一来源（_project_version / /api/version 读取），必须带入镜像
COPY CHANGELOG.md /app/

# Web 层依赖（mineru / vllm / torch / onnxruntime 已在 base 镜像内）
# 固定精确版本，避免镜像重建时依赖漂移；升级需显式改版本并回归。
RUN pip install --no-cache-dir -i https://mirrors.aliyun.com/pypi/simple \
        fastapi==0.115.12 \
        uvicorn==0.34.2 \
        python-multipart==0.0.20 \
        loguru==0.7.3 \
        click==8.3.2

# 输出目录（与历史路径保持一致）
RUN mkdir -p /sgl-workspace/sglang/output /app/output

EXPOSE 7860 7861

# start-period 拉长：vllm 首次加载模型耗时较长
HEALTHCHECK --interval=30s --timeout=10s --start-period=240s --retries=3 \
    CMD curl -f http://localhost:7860/ || exit 1

# base 镜像 ENTRYPOINT 会注入 MINERU_MODEL_SOURCE=local 后 exec "$@"
# 启动本仓库 FastAPI 入口；4.x 引擎选择由 MINERU_MODEL_VLM_ENGINE / tier 决定
CMD ["python3", "gradio_app.py", "--host", "0.0.0.0", "--port", "7860"]
