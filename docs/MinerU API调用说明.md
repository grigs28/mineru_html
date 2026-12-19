# MinerU API 调用说明

> **外部调用入口**：`http://192.168.0.50:8088/ocr/mineru/`
> **HTTPS 入口（需信任内部 CA）**：`https://192.168.0.50:8443/ocr/mineru/`
> **鉴权**：Aster API Key（`X-Api-Key` Header，推荐）
> **返回结果**：异步任务（全局 `obj_...` 对象 ID）/ 同步 ZIP

## 1. 调用方式与鉴权

MinerU 已切换为 Aster 中心统一入口，70/71 节点的 5555/7860 端口不再对外暴露。外部调用只走 50：

| 入口 | 说明 |
|---|---|
| `http://192.168.0.50:8088/ocr/mineru/` | **外部调用使用此地址**；明文 HTTP，仅限内网，不要把 Key 泄露到不可信网络 |
| `https://192.168.0.50:8443/ocr/mineru/` | HTTPS 入口；50 使用内部 `TProxy Root CA` 签发的证书，客户端需信任该 CA（或用 `--cacert tproxy-ca.crt`） |
| `https://192.168.0.50:8443/mineru/...` | 旧入口已 301 到 `/ocr/mineru/...`（仅 GET 兼容；POST 请直接使用新地址） |

### API Key

外部调用使用 Aster 签发的专用 API Key（角色 `user`，不与其他服务共用）：

- 本机/管理员保存位置：`/home/grigs/aster-api-keys/mineru-external.key`（权限 0600，**禁止提交到 git、禁止打印到日志**）；
- 调用时通过请求头传递，推荐 `X-Api-Key`：

```bash
export MINERU_API_KEY="$(cat /home/grigs/aster-api-keys/mineru-external.key)"
# 或调用方从管理员处获取 Key 后设置到环境变量，不要写进代码/仓库
```

支持的传递方式（任选其一）：
- `X-Api-Key: <key>`（推荐）
- `Authorization: Bearer <key>`
- query `?apikey=<key>`（不建议，Key 会进访问日志）

匿名请求返回 `401 {"error":"需要登录或 API Key"}`。Key 按 owner 隔离：用 `mineru-external` 创建的 `upload_with_progress` 任务，只有该 Key 在 `/api/tasks` 能查到；`mineru-ui-08` 是 08 工作台专用 Key，彼此不可混用。

---

## 2. 快速开始

### 2.1 异步方式（推荐）：上传 → 轮询 → 下载

```bash
BASE="http://192.168.0.50:8088/ocr/mineru"
KEY="$(cat /home/grigs/aster-api-keys/mineru-external.key)"

# 1) 上传 PDF/图片，创建任务（自动入队）
curl -sS -H "X-Api-Key: $KEY" \
  -F "files=@/path/to/your.pdf" \
  -F "source=api" \
  -F "tier=standard" \
  "$BASE/api/upload_with_progress"

# 示例响应（HTTP 200）：
# {
#   "task_ids": ["obj_3c7eb2bc635749aba584dcf0802c150e"],
#   "object_ids": ["obj_3c7eb2bc635749aba584dcf0802c150e"],
#   "urls": ["/ocr/mineru/api/task/obj_3c7eb2bc635749aba584dcf0802c150e"],
#   "zip_ids": ["obj_d79e4312cf344d8b82bad11d3f3d6de2"],
#   "zip_urls": ["/api/objects/obj_d79e4312cf344d8b82bad11d3f3d6de2/content"],
#   "queue_status": "running",
#   "message": "成功上传 1 个文件，已自动加入队列"
# }
# 注意：zip_urls 是通用对象路径，OCR 命名空间下请用 zip_ids + /api/download_zip?object_id=<zip_id>

# 2) 轮询任务状态（task_id 为全局对象 ID obj_...）
curl -sS -H "X-Api-Key: $KEY" \
  "$BASE/api/task/obj_3c7eb2bc635749aba584dcf0802c150e"

# 3) 任务完成后下载结果 ZIP（必须使用 zip 对象 ID）
curl -sS -H "X-Api-Key: $KEY" \
  -o result.zip \
  "$BASE/api/download_zip?object_id=obj_d79e4312cf344d8b82bad11d3f3d6de2"
```

> 任务完成后即使 GPU 容器已空闲停止，任务详情和结果下载仍可从宿主机持久化状态/输出目录读取（控制器返回 200）。

### 2.2 同步方式：`/file_parse`

适合单文件、希望直接拿到 ZIP 的场景：

```bash
curl -sS -H "X-Api-Key: $KEY" \
  -F "files=@/path/to/your.pdf" \
  -F "parse_method=auto" \
  -F "backend=vlm-engine" \
  -o result.zip \
  "http://192.168.0.50:8088/ocr/mineru/file_parse"
```

默认返回 ZIP（含解析结果和 `source/` 源文件）。同步 `/file_parse` 不产生中心 `task` 对象，不会出现在 `/api/tasks`；请直接使用返回的 ZIP。任务完成后控制器仍会把源文件和结果推送到 08 工作台。

### 2.3 WebUI 管理结果

外部 API 提交的任务（以及 08 页面自己上传的任务）完成后，控制器会把源文件和解析结果推送到 08 工作台，可直接打开：

**http://192.168.0.8:5560/**

在 WebUI 中可以：

- 查看所有任务列表与状态（含外部 API 任务）；
- 在线预览解析结果（Markdown / 结构化 JSON / 图片）；
- 查看/下载源 PDF；
- 下载单个任务 ZIP 或批量打包下载；
- 删除/隐藏不需要的任务记录（清理 08 本地副本）。

说明：08 使用专用 Key `mineru-ui-08` 访问中心；外部调用 Key（如 `mineru-external`）创建的任务在中心 `/api/tasks` 只对该 Key 可见，但控制器仍会把源文件和结果推送到 08，因此 08 页面同样可以查看和管理结果。

### 2.4 完整示例脚本

仓库提供 `examples/mineru_api_example.sh`（读取环境变量或 Key 文件，不硬编码密钥）：

```bash
MINERU_API_KEY_FILE=/home/grigs/aster-api-keys/mineru-external.key \
  bash examples/mineru_api_example.sh /path/to/your.pdf
```

---

## 3. API 参考（经中心已登记路由）

基础路径：`http://192.168.0.50:8088/ocr/mineru`（以下均需带 API Key 请求头）。

### 3.1 POST `/api/upload_with_progress` — 上传并创建异步任务

`multipart/form-data`：

| 参数 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `files` | File[] | 是 | PDF / PNG / JPG / JPEG / BMP / WEBP / TIFF / GIF |
| `source` | string | 否 | 任务来源标记，默认 `api` |
| `tier` | string | 否 | 解析档位：`flash` / `basic` / `standard`（默认）/ `advanced` |

响应 `200`：`task_ids`（全局 `obj_...` 任务对象 ID）、`object_ids`、`urls`、`zip_ids`、`zip_urls`、`queue_status`、`message`。  
说明：上传成功会自动入队并开始处理；未完成任务在同一 placement 内可复用，不同调用方/Key 的任务相互隔离。大文件不限大小，流式上传。

### 3.2 POST `/file_parse` — 同步解析

`multipart/form-data` 常用参数：

| 参数 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `files` | File[] | — | 必填；支持格式同上 |
| `parse_method` | string | `auto` | `auto` / `txt` / `ocr`（VLM 后端下统一 VLM 解析） |
| `backend` | string | `vlm-engine` | 兼容历史值，内部固定 VLM 引擎 |
| `formula_enable` / `table_enable` | boolean | `true` | 公式/表格识别 |
| `return_md` / `return_images` | boolean | `true` | 返回 Markdown / 图片（JSON 模式） |
| `response_format_zip` | boolean | `true` | `true` 返回 ZIP，`false` 返回 JSON |
| `start_page_id` / `end_page_id` | int | `0` / `99999` | 页范围 |

响应：默认 `application/zip`，包含结果目录与 `source/` 源文件。

### 3.3 GET `/api/tasks` — 任务对象列表（按 owner 过滤）

查询参数：
- `limit`：1~200，默认 50
- `offset`：分页偏移，默认 0
- `status`：可选状态过滤
- `server_id`：可选节点过滤

响应示例：

```json
{
  "ok": true,
  "tasks": [
    {
      "id": "obj_3c7eb2bc635749aba584dcf0802c150e",
      "task_id": "obj_3c7eb2bc635749aba584dcf0802c150e",
      "object_id": "obj_3c7eb2bc635749aba584dcf0802c150e",
      "local_id": "45147f3d-4574-4f15-8764-e9379859e0df",
      "status": "completed",
      "created_at": 1797686995.92827,
      "updated_at": 1797686999.75726,
      "server_id": "srv-70",
      "url": "/ocr/mineru/api/task/obj_3c7eb2bc635749aba584dcf0802c150e"
    }
  ],
  "total": 1,
  "limit": 50,
  "offset": 0
}
```

- 只返回当前 API Key owner 的任务对象；`created_at/updated_at` 为 Unix 秒；
- 状态由节点上报（常见 `queued` / `processing` / `completed` / `failed`）；
- 仅 `upload_with_progress` 产生的任务注册为对象；同步 `/file_parse` 不在此列表。

### 3.4 GET `/api/task/{obj_task}` — 任务详情

```bash
curl -sS -H "X-Api-Key: $KEY" \
  "$BASE/api/task/obj_3c7eb2bc635749aba584dcf0802c150e"
```

返回包含 `filename`、`size`、`status`、`result_path` 等字段，以及 `_center` 对象映射：

```json
{
  "task_id": "45147f3d-...",
  "filename": "example.pdf",
  "status": "completed",
  "result_path": "./output/<top>/vlm",
  "_center": {
    "task_object_id": "obj_...",
    "zip_object_id": "obj_d79e4312cf344d8b82bad11d3f3d6de2",
    "zip_url": "/ocr/mineru/api/download_zip?object_id=obj_d79e4312cf344d8b82bad11d3f3d6de2",
    "output_object_id": "obj_...",
    "output_url": "/ocr/mineru/output/raw/obj_...",
    "output_top": "<top>"
  }
}
```

容器空闲停止后仍可读取（宿主机持久化索引/输出目录）。

### 3.5 GET `/api/download_zip` — 下载结果 ZIP

必须提供 zip 对象定位参数：`object_id=<zip对象ID>`（或 `task_id=<zip对象ID>`）：

```bash
curl -sS -H "X-Api-Key: $KEY" -o result.zip \
  "$BASE/api/download_zip?object_id=obj_d79e4312cf344d8b82bad11d3f3d6de2"
```

- 返回 `application/zip`，包含解析结果与 `source/` 源文件；
- 缺少定位参数或传错对象类型返回 400/404；
- 容器空闲停止后仍可下载。

### 3.6 GET `/output/raw/{obj_output}/<相对路径>` — 读取原始结果文件

用详情 `_center.output_object_id`（或 `output_url`）定位结果顶层目录，再拼相对路径：

```bash
# 结构化内容
curl -sS -H "X-Api-Key: $KEY" \
  "$BASE/output/raw/obj_<output>/vlm/structured_content.json"

# 源 PDF
curl -sS -H "X-Api-Key: $KEY" \
  -o source.pdf \
  "$BASE/output/raw/obj_<output>/vlm/source/example.pdf"
```

### 3.7 辅助接口

| 接口 | 说明 |
|---|---|
| `GET /ocr/mineru/health` | 节点/控制器健康观测（200 JSON） |
| `GET /ocr/mineru/` | 服务信息（200 JSON；注意必须有末尾 `/`） |
| `GET /api/version` | 节点引擎版本（需引擎容器在线；空闲停止时可能 502） |

---

## 4. 不可用/未登记路径说明

经中心 `/ocr/mineru/*` 访问时，以下路径不在已登记契约内，返回 404，请不要使用：

- `GET /api/task/{id}/markdown`、`/api/task/{id}/asset`、`/api/task/{id}/download`、`/api/task/{id}/source`（请使用 ZIP 或 `output/raw`）
- `GET /api/queue/status`、`POST /api/queue/start|stop`（上传自动入队，不需要手动启停队列）
- `GET/POST /api/file_list`、`/api/remove_file`、`/api/clear_all`、`/api/retention`
- `/api/v1/files/{id}/assets`、`/asset`（需 `asset` 对象，MinerU 当前不注册）
- `/docs`、`/redoc`（引擎 headless 模式不提供在线文档）

`http://192.168.0.50:8088/ocr/mineru`（无末尾 `/`）当前无 301；请使用 `/ocr/mineru/` 或具体 `/ocr/mineru/api/...` 路径。

---

## 5. 08 WebUI 工作台与结果保存（可管理结果）

- 08 WebUI 地址：**http://192.168.0.8:5560/**，可直接在页面查看、预览（Markdown/JSON/图片）、查看源 PDF、下载 ZIP/批量下载、删除/隐藏任务；通过专用 Key `mineru-ui-08` 访问中心；
- 70/71 控制器在任务完成后会把**源文件 + 解析结果**推送到 08 内部接口（`POST /internal/ingest/task`，共享 token 鉴权），08 确认（ACK）后控制器才允许空闲停容器；
- 08 本地长期保存收到的源文件和结果，可在 08 页面预览/下载；外部 API 调用方仍通过本说明中的 50 中心接口查询/下载；
- 外部 API Key 创建的任务 owner 归该 Key（如 `mineru-external`），在中心 `/api/tasks` 只对本 Key 可见，但结果同样会由控制器推送到 08 工作台。

---

## 6. 注意事项

1. **Key 安全**：Key 只能放在环境变量或 0600 文件中；不要写进代码、git、聊天记录或 URL query；8088 为明文 HTTP，生产跨不可信网络请改用 8443 + 内部 CA。
2. **证书**：使用 8443 HTTPS 时，客户端需信任内部 `TProxy Root CA`（50 上 `/etc/nginx/ssl/tproxy-ca.crt`，也可从 `https://192.168.0.50:8443/api/tls/cert` 获取），或用 `curl --cacert tproxy-ca.crt` / Python `verify=<ca路径>`。
3. **文件大小**：不设固定大小上限（流式落盘/转发）；请控制单次并发与调用侧超时，同步解析默认请求可能需要数十秒到数分钟。
4. **并发与排队**：中心按 70 GPU0 / 70 GPU1 / 71 GPU0 三个单卡组轮转分发（每组每轮 `effective_workers=2` 个连续请求），节点每卡 2 并发、其余排队；空闲 15 秒后停止容器并释放租约，再次请求会冷加载模型（首个请求耗时较长）。
5. **任务状态**：`upload_with_progress` 返回的 `task_ids` 为全局对象 ID `obj_...`；下载 ZIP 时必须使用对应的 `zip_ids` 对象 ID，不要用任务 ID 当 zip 对象。
6. **旧入口**：`http://192.168.0.71:5555/...`、`http://192.168.0.70:5555/...`、旧 `/mineru/` 已停用/不对外；请全部迁移到 `http://192.168.0.50:8088/ocr/mineru/...`。
