# MinerU 多卡控制器（70）

复用 71 的 MinerU 容器与 sleep/wake 控制面，把 70 上的 GPU 0/1 按需分配给解析任务：

- 拉取中心 `GET /api/cluster/config`（节点令牌 + CA），读取 `domains.OCR.models.mineru.gpus`（兼容 `domains.OCR.gpus`）作为本机允许 GPU；
- 每个 GPU 预创建一个 `mineru-web` 容器（`device_ids` 固定宿主机物理卡、常驻运行、`MINERU_CONTROL_AUTO_LOAD=0`）；
- 来任务先选允许的空闲卡，向中心申请单卡租约（`domain=OCR`, `gpus=[gpu]`, `group_id=mineru-gpu-<gpu>`）；**加载前清卡**：先 ImageHub `image/release` 卸载其它图像模型，清不掉再 `systemctl stop`/`docker stop`，最后才 kill 占用进程；然后调该卡 `/control/load`，就绪后转发；
- 已有就绪卡满载且还有允许的空闲卡时，为后续并发请求再申请另一张卡租约并加载；
- **默认空闲策略（按卡/GPU 组独立）**：任务结束后保持 `ready` + 租约 `MINERU_CTRL_IDLE_GRACE_S=15` 秒，期间来新任务直接复用已加载模型；满 15 秒仍空闲则依次执行：
  1. 调该卡 `/control/unload` 卸载模型；
  2. 若 `MINERU_CTRL_FULL_VRAM_RELEASE=1`（默认）且 `cards.json` 该卡配置了 `container`，执行 `docker stop -t 10 -- <container>`，并确认容器 `State.Running=false` 且 `nvidia-smi` 计算进程中没有该容器 cgroup 的 PID（查询失败按未确认处理），确认后该容器全部 GPU 显存（包括主进程约 256MiB CUDA 上下文）才视为释放；
  3. 确认全释放后再向中心释放该卡租约（`group_id=mineru-gpu-<gpu>`）。
  下次该卡接活时：拿租约 → 清卡器 → `docker start -- <container>` 并轮询 `/control/health` 直到 `ok=true`、`model_loaded=false`、`state=unloaded`（超时 `MINERU_CTRL_FULL_RELEASE_TIMEOUT_S=120`）→ `/control/load` 加载模型。
  GPU0 空闲释放不影响仍在工作/驻留的 GPU1；71 与 70 控制器各自独立计时和释放；控制器每卡独立 tick，某卡卸载/停止耗时不会阻塞其它卡续租/空闲释放。
- **失败处理**：卸载或停止容器失败时不退租，卡进入 `error` 并按 `MINERU_CTRL_RETRY_BACKOFF_S`（最小 2 秒）退避重试，确认显存释放成功后才释放租约并回到 `idle`；
- `MINERU_CTRL_AUTO_UNLOAD` 默认 `1`；`MINERU_CTRL_AUTO_RELEASE_LEASE`（干完活退租但保留模型 `loaded_hot`）**仅在 `AUTO_UNLOAD=0` 时生效**，此时按 `MINERU_CTRL_LEASE_RELEASE_GRACE_S` 退租不卸载，下次任务重新拿租约后直接复用；新空闲全释放模式配置 `AUTO_RELEASE_LEASE=0`；
- 收到 `POST /control/unload`（`X-Control-Token` 必须为控制器状态令牌 `MINERU_CTRL_TOKEN`，支持 `?force=1`）时：卸载所有已加载卡并确认显存释放后释放租约；忙（active>0）返回 409；控制面卸载失败且配置了 `container` 时兜底：`FULL_VRAM_RELEASE=1` 直接 `docker stop` 容器彻底释放，`FULL_VRAM_RELEASE=0` 才用 `docker restart` 兜底；`GET /control/health` 仅接受控制器状态令牌
- MinerU 容器默认 `MINERU_CONTROL_UNLOAD_MODE=shutdown`（全释放 EngineCore；主进程保留任务列表，约留 256MiB CUDA 上下文）；设 `sleep` 可恢复 vLLM sleep 秒级唤醒
- 对外仍暴露原 MinerU API（默认 `0.0.0.0:5555`），按 `task_id` 把查询/Markdown/下载/输出文件路由回创建任务的卡，`/api/tasks` 聚合两张卡；控制器停机（systemd stop）只做控制面卸载+退租，不重启/停止容器。

> **代价/注意**：停止容器后该卡内存任务列表丢失（`/api/tasks` 记录丢失；已完成结果文件仍在 `/app/output` 保留），下次任务需冷加载（容器启动 + 模型加载）；未配置 `container` 的卡只能控制面卸载，主进程约 256MiB CUDA 上下文无法清掉。详细链路与验证见 [`docs/multicard-idle-full-release.md`](../docs/multicard-idle-full-release.md)。

## 配置

`/etc/mineru/cards.json`（0600，见 `deploy/cards.example.json`）：
每卡 `gpu`（宿主机物理号）、`api_url`/`control_url`（必须是回环 http）、`control_token`，以及可选的 `container`（容器名，全释放 stop/start 与卸载兜底必需）。

`/etc/mineru/multicard.env`（0600）：完整变量见 `deploy/multicard.env.example`。关键策略变量：

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `MINERU_CTRL_IDLE_GRACE_S` | `15` | 任务结束后保持 ready + 租约的空闲宽限秒数，期间新任务直接复用 |
| `MINERU_CTRL_AUTO_UNLOAD` | `1` | 空闲到期自动卸载并退租；设为 `0` 时配合 `AUTO_RELEASE_LEASE` 走旧模式 |
| `MINERU_CTRL_AUTO_RELEASE_LEASE` | `0` | 仅在 `AUTO_UNLOAD=0` 时生效：干完活退租但保留模型（`loaded_hot`）；新空闲全释放模式保持 `0` |
| `MINERU_CTRL_FULL_VRAM_RELEASE` | `1` | 控制面卸载后停止卡容器清掉主进程 CUDA 上下文，显存全释放；未配置 `container` 时跳过 |
| `MINERU_CTRL_FULL_RELEASE_TIMEOUT_S` | `120` | 容器 stop/start 超时及启动后 `/control/health` 就绪确认超时（秒） |
| `MINERU_CTRL_UNLOAD_FORCE_FALLBACK` | `1` | 卸载失败且配置了 `container` 时兜底：`FULL_VRAM_RELEASE=1` 直接 `docker stop`，`=0` 用 `docker restart` |
| `MINERU_CTRL_LEASE_TTL_S` | `900` | 中心租约 TTL（秒），按 `MINERU_CTRL_LEASE_RENEW_RATIO` 提前续租 |
| `MINERU_CTRL_PER_CARD_CAPACITY` | `2` | 每卡并发容量（引擎每卡统一 2 槽位，其余排队） |
| `MINERU_CTRL_TOKEN` | 无 | 控制器状态/控制令牌（`/status`、`/control/*`），未设置则控制面拒绝 |

部署示例（70）：

```dotenv
MINERU_CTRL_AUTO_UNLOAD=1
MINERU_CTRL_AUTO_RELEASE_LEASE=0
MINERU_CTRL_IDLE_GRACE_S=15
MINERU_CTRL_FULL_VRAM_RELEASE=1
MINERU_CTRL_FULL_RELEASE_TIMEOUT_S=120
```

中心令牌从 `/etc/imagehub/agent.env` 的 `IMAGEHUB_AGENT_TOKEN` 读取，不写进本服务配置。

## 启动

```bash
# 代码放 /opt/mineru-controller，使用系统自带依赖完整的 python
cd /opt/mineru-controller && /opt/conda3/bin/python3 -m multicard
```

systemd 单元见 `deploy/mineru-controller.service`。
状态：`GET /health`（精简）、`GET /status`（需 `X-Controller-Token: $MINERU_CTRL_TOKEN`，含每卡 `model_state`/`lease`/`lease_id`/`last_error`）。
