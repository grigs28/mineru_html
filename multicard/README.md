# MinerU 多卡控制器（70）

复用 71 的 MinerU 容器与 sleep/wake 控制面，把 70 上的 GPU 0/1 按需分配给解析任务：

- 拉取中心 `GET /api/cluster/config`（节点令牌 + CA），读取 `domains.OCR.models.mineru.gpus`（兼容 `domains.OCR.gpus`）作为本机允许 GPU；
- 每个 GPU 预创建一个 `mineru-web` 容器（`device_ids` 固定宿主机物理卡、常驻运行、`MINERU_CONTROL_AUTO_LOAD=0`）；
- 来任务先选允许的空闲卡，向中心申请单卡租约（`domain=OCR`, `gpus=[gpu]`, `group_id=mineru-gpu-<gpu>`）；**加载前清卡**：先 ImageHub `image/release` 卸载其它图像模型，清不掉再 `systemctl stop`/`docker stop`，最后才 kill 占用进程；然后调该卡 `/control/load`，就绪后转发；
- 已有就绪卡满载且还有允许的空闲卡时，为后续并发请求再申请另一张卡租约并加载；
- 默认**干完活退租但保留模型**（`MINERU_CTRL_AUTO_UNLOAD=0`、`MINERU_CTRL_AUTO_RELEASE_LEASE=1`）：任务结束后释放中心租约但不卸载模型（`loaded_hot`），下次任务重新拿租约后直接复用；配置收缩/停机仍会安全卸载
- 收到 `POST /control/unload`（`X-Control-Token` 必须为控制器状态令牌 `MINERU_CTRL_TOKEN`，支持 `?force=1`）时：卸载所有已加载卡并确认显存释放后释放租约；忙（active>0）返回 409；控制面卸载失败且配置了 `container` 时用 `docker restart` 兜底；`GET /control/health` 仅接受控制器状态令牌
- MinerU 容器默认 `MINERU_CONTROL_UNLOAD_MODE=shutdown`（全释放 EngineCore；主进程保留任务列表，约留 256MiB CUDA 上下文）；设 `sleep` 可恢复 vLLM sleep 秒级唤醒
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
