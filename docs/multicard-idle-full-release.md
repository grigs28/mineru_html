# 多卡控制器空闲全释放显存与退租（v1.2.49）

本文说明 70（以及复用同款控制器的 71）多卡控制器在任务结束后“空闲 15 秒 → 卸载 → 全释放显存 → 退租”的策略、链路、失败处理、限制与验证方法。代码位于 `multicard/service.py`、`multicard/config.py`。

## 策略概览

- 控制器按卡（GPU 组）独立管理租约与模型状态；不同卡之间互不影响，71 与 70 控制器也各自独立。
- 任务结束（`busy` 归零，`last_active` 更新）后，默认保持 `ready` + 租约 `MINERU_CTRL_IDLE_GRACE_S=15` 秒：
  - 15 秒内来新任务：直接复用已加载模型，不重新加载、不停启容器；
  - 满 15 秒仍空闲：执行卸载/全释放/退租链路。
- `MINERU_CTRL_AUTO_UNLOAD` 默认 `1`。
- `MINERU_CTRL_AUTO_RELEASE_LEASE`（干完活退租但保留模型 `loaded_hot`）**仅在 `AUTO_UNLOAD=0` 时生效**，此时按 `MINERU_CTRL_LEASE_RELEASE_GRACE_S` 退租不卸载；启用空闲全释放模式时保持 `AUTO_RELEASE_LEASE=0`，避免任务结束立即退租。

部署配置示例：

```dotenv
MINERU_CTRL_AUTO_UNLOAD=1
MINERU_CTRL_AUTO_RELEASE_LEASE=0
MINERU_CTRL_IDLE_GRACE_S=15
MINERU_CTRL_FULL_VRAM_RELEASE=1
MINERU_CTRL_FULL_RELEASE_TIMEOUT_S=120
```

## 链路与时序

后台 tick 每 0.5 秒检查一次各卡状态（任务状态另按 `MINERU_CTRL_TASK_POLL_S=1.0` 秒轮询上游 `/api/tasks`），因此实际触发时间略晚于 15 秒（通常 15～16 秒内）。控制器每卡独立 tick，某卡卸载/停止耗时不会阻塞其它卡续租或空闲释放。

单卡一次完整链路：

```
租约 mineru-gpu-<gpu>
        │ 拿租约 → 清卡器 → docker start -- <container>
        │ 轮询 <card>/control/health 直到 ok=true、model_loaded=false、state=unloaded
        │ （超时 FULL_RELEASE_TIMEOUT_S，默认 120s）→ POST <card>/control/load
        ▼
     ready ──(有新任务)──► 直接复用模型
        │
        │ 任务结束，空闲满 IDLE_GRACE_S(15s)
        ▼
    unloading
        │ ① POST <card>/control/unload（超时 UNLOAD_TIMEOUT_S，默认 90s）
        │    卸载模型 / 退出 EngineCore
        ▼
        │ ② FULL_VRAM_RELEASE=1 且 cards.json 该卡配置了 container：
        │    docker stop -t 10 -- <container>
        │    显存确认：容器 Running=false 且 nvidia-smi 计算进程无该容器 cgroup PID
        │    （容器进程退出后含主进程约 256MiB CUDA 上下文在内的显存全部释放）
        │    （命令受 FULL_RELEASE_TIMEOUT_S 限制，默认 120s）
        ▼
        │ ③ 显存确认全部释放后，向中心释放该卡租约
        │    POST /api/cluster/lease/release（group_id=mineru-gpu-<gpu>）
        ▼
      idle（无租约、容器已停止、引擎显存占用 0 MiB）
```

说明：

- 步骤 ② 用于清掉 MinerU 主进程约 256MiB 的残留 CUDA 上下文；`docker stop` 后通过 `docker inspect State.Running=false` + `nvidia-smi --query-compute-apps` 核对没有属于该容器 cgroup 的进程，任一不满足或查询失败（fail-closed）都视为未确认，不释放租约。
- 下次该卡接活时重新 `docker start -- <container>`，并轮询 `/control/health` 确认 `ok=true`、`model_loaded=false`、`state=unloaded`，再调用 `/control/load` 加载模型。
- 若 `MINERU_CTRL_FULL_VRAM_RELEASE=0`，则只做步骤 ① 控制面卸载，然后直接退租。
- 若该卡未配置 `container`，即使 `FULL_VRAM_RELEASE=1` 也无法停止容器，只能完成控制面卸载后退租（约 256MiB 残留无法清）。
- 15 秒内新任务复用同一模型；新任务完成后重新开始 15 秒计时。
- 按卡独立：70 上 GPU0 空闲 15 秒后退租并全释放，不影响 GPU1 仍保持 `ready`/处理任务。
- 显式 `POST /control/unload`、配置收缩（卡不再被允许）等路径也复用同一套“确认卸载 + 全释放”逻辑，未确认前不会释放租约；控制器停机（systemd stop）只做控制面卸载并退租，不重启/停止卡容器。

## 失败处理

- 步骤 ① 卸载失败：
  - `UNLOAD_FORCE_FALLBACK=1` 且配置了 `container` 时兜底：`FULL_VRAM_RELEASE=1` 直接 `docker stop` 容器（彻底释放）；`FULL_VRAM_RELEASE=0` 才用 `docker restart` 兜底并确认 `model_loaded=false`；
  - 兜底也失败则卡进入 `error`，**保留租约**，按 `max(2, RETRY_BACKOFF_S)` 秒退避重试。
- 步骤 ② 停止/全释放失败：返回错误 `full_release_stop_failed`，卡进入 `error`，**保留租约**，按退避重试；重试时会重新确认/执行全释放，成功后才退租并回到 `idle`。
- 下次接活时 `docker start`/健康就绪轮询失败：返回错误 `container_start_failed`，同样保留租约、进入 `error` 退避重试。
- 步骤 ③ 退租失败：卡回到 `idle` 但保留本地租约记录，按退避重试 release（中心返回 404/409 即租约已丢失，本地视为已退租）。
- 激活失败/取消收尾：先确认卸载与全释放，再决定是否释放租约；未确认时保留租约，避免其它节点误抢带残留显存的卡。
- 原则：**在显存未确认全部释放前，绝不向中心退租**；卡在 `error` 期间阻断新任务调度，直到重试成功。

## 代价与限制

- 停止容器后该卡内存中的任务列表丢失（`/api/tasks` 记录丢失；已完成的结果文件仍保留在 `/app/output`；控制器会把上游消失的任务从本地 `task_map` 清理）。
- 下次任务需要冷加载：容器启动 + 模型加载（比纯控制面卸载更慢）。
- 未配置 `container` 的卡无法全释放，仅控制面卸载；如需 0 MiB 引擎占用必须在 `cards.json` 配置每卡的 `container`（如 `mineru-web-0` / `mineru-web-1`）。
- 全释放期间该卡处于 `unloading`/`error`，不能接受新任务；另一张卡不受影响（每卡独立 tick）。

## 验证方法

### 1. 查看控制器 `/status`

`/status` 需要控制器令牌（`X-Controller-Token`）：

```bash
curl -s -H "X-Controller-Token: $MINERU_CTRL_TOKEN" http://127.0.0.1:5555/status | python3 -m json.tool
```

关注每张卡：

- 任务完成 0～15 秒内：`model_state="ready"`、`lease=true`、`lease_id`/`lease_epoch` 非空；
- 满 15 秒后：短暂 `unloading`，成功后 `model_state="idle"`、`lease=false`、`lease_id=null`、`last_error=null`；
- 失败时：`model_state="error"`、`lease=true`，`last_error` 为 `full_release_stop_failed`、`container_start_failed` 或 `unload: ...` 等，随后按退避自动重试。

`/health`（无需令牌）提供精简版：每卡 `model_state`、`active`、`lease`（布尔）、`last_error`。

### 2. 查看中心租约

在可访问 Aster 中心的节点上用节点令牌查询集群状态（令牌取 `/etc/imagehub/agent.env` 的 `IMAGEHUB_AGENT_TOKEN`，CA 用 `/etc/imagehub/agent-ca.crt`）：

```bash
curl -s --cacert /etc/imagehub/agent-ca.crt \
  -H "X-Agent-Token: $IMAGEHUB_AGENT_TOKEN" \
  https://192.168.0.50:8443/api/cluster/status | python3 -m json.tool
```

查看 `srv-70`（以及 `srv-d314847b` 等 71 节点）的 `leases`：全释放完成时应为空 `leases=[]`；占用期间应能看到该卡的 `group_id=mineru-gpu-<gpu>` 租约。

### 3. 查看 GPU 显存

```bash
watch -n 1 nvidia-smi
```

- 任务完成 15 秒宽限期内：引擎显存仍占用（模型保持加载，便于热复用）；
- 全释放完成后：MinerU 容器在该卡的引擎占用为 0 MiB（若同卡无其它服务，整卡显存应接近 0；有 ComfyUI 等其它进程时需扣除其占用）；
- 若仅有控制面卸载（未配置 `container` 或 `FULL_VRAM_RELEASE=0`），通常仍余约 256MiB 主进程 CUDA 上下文。

### 4. 多卡独立性验证

1. 同时提交两个任务分别落到 GPU0/GPU1；
2. 让 GPU0 先完成，等待 15 秒：`/status` 中卡 0 变为 `idle`/无租约，卡 1 仍为 `ready`/有租约且 `active>0`；
3. 中心 `leases` 中只应释放 `mineru-gpu-0`，`mineru-gpu-1` 仍在；
4. `nvidia-smi` 中 GPU0 显存回落，GPU1 保持模型占用。
