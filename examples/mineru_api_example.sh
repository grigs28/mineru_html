#!/usr/bin/env bash
# MinerU 外部 API 调用示例：上传 -> 轮询 -> 下载结果 ZIP
# 用法：
#   MINERU_API_KEY_FILE=/home/grigs/aster-api-keys/mineru-external.key \
#     bash examples/mineru_api_example.sh /path/to/your.pdf
# 或：
#   MINERU_API_KEY='<your-aster-api-key>' bash examples/mineru_api_example.sh file.pdf
set -euo pipefail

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

json_get() {
  python3 -c 'import sys,json; d=json.load(sys.stdin); print(eval(sys.argv[1], {"d": d}))' "$1"
}

echo "上传: $FILE -> $BASE/api/upload_with_progress"
UPLOAD_RESP="$(curl -sS --fail-with-body \
  -H "X-Api-Key: $KEY" \
  -F "files=@${FILE}" \
  -F "source=api" \
  -F "tier=standard" \
  "$BASE/api/upload_with_progress")"
TASK_ID="$(printf '%s' "$UPLOAD_RESP" | json_get 'd["task_ids"][0]')"
ZIP_ID="$(printf '%s' "$UPLOAD_RESP" | json_get '(d.get("zip_ids") or [""])[0]')"
echo "task_id=$TASK_ID zip_id=$ZIP_ID"

if [ -z "$TASK_ID" ] || [ -z "$ZIP_ID" ]; then
  echo "上传响应缺少 task_ids/zip_ids: $UPLOAD_RESP" >&2
  exit 1
fi

echo "轮询任务状态..."
STATUS=""
for _ in $(seq 1 300); do
  DETAIL="$(curl -sS --fail-with-body -H "X-Api-Key: $KEY" "$BASE/api/task/$TASK_ID")"
  STATUS="$(printf '%s' "$DETAIL" | json_get 'd.get("status","")')"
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
echo "下载结果: $OUT"
curl -sS --fail-with-body -H "X-Api-Key: $KEY" \
  -o "$OUT" "$BASE/api/download_zip?object_id=$ZIP_ID"
echo "完成: $OUT"
