#!/usr/bin/env bash
# MinerU 外部 API 调用示例：上传 -> 轮询 -> 下载结果 ZIP
# 用法：
#   MINERU_API_KEY_FILE=/home/grigs/aster-api-keys/mineru-external.key \
#     bash examples/mineru_api_example.sh /path/to/your.pdf
# 或：
#   MINERU_API_KEY='<your-aster-api-key>' bash examples/mineru_api_example.sh file.pdf
# 可选环境变量：
#   MINERU_API_BASE   默认 http://192.168.0.50:8088/ocr/mineru（明文 HTTP，仅限可信内网）
#                     生产建议 https://192.168.0.50:8443/ocr/mineru 并设置 MINERU_CA_CERT
#   MINERU_CA_CERT    自定义 CA 证书路径（如 tproxy-ca.crt），用于 HTTPS 校验
set -euo pipefail
umask 077

BASE="${MINERU_API_BASE:-http://192.168.0.50:8088/ocr/mineru}"
FILE="${1:-}"
if [ -z "$FILE" ] || [ ! -f "$FILE" ]; then
  echo "用法: MINERU_API_KEY_FILE=<key文件> bash $0 <PDF或图片文件>" >&2
  exit 1
fi

KEY="${MINERU_API_KEY:-}"
if [ -z "$KEY" ] && [ -n "${MINERU_API_KEY_FILE:-}" ]; then
  KEY="$(tr -d '\r\n' < "$MINERU_API_KEY_FILE")"
fi
if [ -z "$KEY" ]; then
  echo "请设置 MINERU_API_KEY 或 MINERU_API_KEY_FILE" >&2
  exit 1
fi

case "$BASE" in
  http://*)
    echo "警告: 当前使用明文 HTTP ($BASE)，API Key 会明文传输；仅限可信内网，生产请改用 HTTPS 8443 + MINERU_CA_CERT" >&2
    ;;
esac

TMP_ROOT="$(mktemp -d)"
CURL_CFG="$TMP_ROOT/curl.cfg"
cleanup() {
  rm -rf "$TMP_ROOT"
  if [ -n "${OUT_TMP:-}" ] && [ -e "$OUT_TMP" ]; then
    rm -f "$OUT_TMP"
  fi
}
trap cleanup EXIT

# Key 只写入 0600 临时 curl 配置，不出现在命令行参数/进程列表
KEY_ESC="${KEY//\\/\\\\}"
KEY_ESC="${KEY_ESC//\"/\\\"}"
printf 'header = "X-Api-Key: %s"\n' "$KEY_ESC" > "$CURL_CFG"
chmod 600 "$CURL_CFG"

CURL=(curl -sS --fail-with-body -K "$CURL_CFG")
if [ -n "${MINERU_CA_CERT:-}" ]; then
  CURL+=(--cacert "$MINERU_CA_CERT")
fi

parse_upload() {
  python3 -I -c 'import sys,json; d=json.load(sys.stdin); t=d.get("task_ids") or []; z=d.get("zip_ids") or []; print(t[0] if t else ""); print(z[0] if z else "")'
}
parse_status() {
  python3 -I -c 'import sys,json; d=json.load(sys.stdin); print(d.get("status") or "")'
}

echo "上传: $FILE -> $BASE/api/upload_with_progress"
UPLOAD_RESP="$("${CURL[@]}" \
  -F "files=@${FILE}" \
  -F "source=api" \
  -F "tier=standard" \
  "$BASE/api/upload_with_progress")"
TASK_ID="$(printf '%s' "$UPLOAD_RESP" | parse_upload | sed -n '1p')"
ZIP_ID="$(printf '%s' "$UPLOAD_RESP" | parse_upload | sed -n '2p')"
echo "task_id=$TASK_ID zip_id=$ZIP_ID"

if [ -z "$TASK_ID" ] || [ -z "$ZIP_ID" ]; then
  echo "上传响应缺少 task_ids/zip_ids: $UPLOAD_RESP" >&2
  exit 1
fi

echo "轮询任务状态..."
STATUS=""
for _ in $(seq 1 300); do
  DETAIL="$("${CURL[@]}" "$BASE/api/task/$TASK_ID")"
  STATUS="$(printf '%s' "$DETAIL" | parse_status)"
  echo "  status=$STATUS"
  case "$STATUS" in
    completed) break ;;
    failed) echo "任务失败: $DETAIL" >&2; exit 1 ;;
  esac
  sleep 2
done
if [ "$STATUS" != "completed" ]; then
  echo "轮询超时" >&2
  exit 1
fi

OUT="${FILE%.*}.zip"
if [ "$OUT" = "$FILE" ]; then
  OUT="${FILE}.result.zip"
fi
if [ -L "$OUT" ] || [ -e "$OUT" ]; then
  echo "输出文件已存在或为符号链接，拒绝覆盖: $OUT" >&2
  exit 1
fi
echo "下载结果: $OUT"
OUT_TMP="$(mktemp "${OUT}.part.XXXXXX")"
"${CURL[@]}" -o "$OUT_TMP" "$BASE/api/download_zip?object_id=$ZIP_ID"
if [ -L "$OUT" ] || [ -e "$OUT" ]; then
  echo "输出文件已存在或为符号链接，拒绝覆盖: $OUT" >&2
  exit 1
fi
mv -n "$OUT_TMP" "$OUT"
OUT_TMP=""
echo "完成: $OUT"
