# MinerU 多卡控制器（70）

复用 71 的 MinerU 容器与 sleep/wake 控制面，把 70 上的 GPU 0/1 按需分配给解析任务：

- 拉取中心 `GET /api/cluster/config`（节点令牌 + CA），读取 `domains.OCR.models.mineru.gpus`（兼容 `domains.OCR.gpus`）作为本机允许 GPU；
- 每个 GPU 预创建一个 `mineru-web` 容器（`device_ids` 固定宿主机物理卡、常驻运行、`MINERU_CONTROL_AUTO_LOAD=0`）；
- 来任务先选允许的空闲卡，向中心申请单卡租约（`domain=OCR`, `gpus=[gpu]`, `group_id=mineru-gpu-<gpu>`），再调该卡 `/control/load`，就绪后转发；
- 已有就绪卡满载且还有允许的空闲卡时，为后续并发请求再申请另一张卡租约并加载；
- 某卡任务清空且超过空闲宽限期后，调 `/control/unload`（vLLM sleep），确认后 `release` 该卡租约；另一张卡不受影响；
- 对外仍暴露原 MinerU API（默认 `0.0.0.0:5555`），按 `task_id` 把查询/Markdown/下载/输出文件路由回创建任务的卡，`/api/tasks` 聚合两张卡；启动/停止时卸载残留模型并释放租约。

## 配置

`/etc/mineru/cards.json`（0600，见 `deploy/cards.example.json`）：
每卡 `gpu`（宿主机物理号）、`api_url`/`control_url`（必须是回环 http）、`control_token`。

`/etc/mineru/multicard.env`（0600）：见 `deploy/multicard.env.example`。
中心令牌从 `/etc/imagehub/agent.env` 的 `IMAGEHUB_AGENT_TOKEN` 读取，不写进本服务配置。

## 启动

```bash
# 代码放 /opt/mineru-controller，使用系统自带依赖完整的 python
cd /opt/mineru-controller && /opt/conda3/bin/python3 -m multicard
```

systemd 单元见 `deploy/mineru-controller.service`。
状态：`GET /health`（精简）、`GET /status`（需 `X-Controller-Token: $MINERU_CTRL_TOKEN`）。
