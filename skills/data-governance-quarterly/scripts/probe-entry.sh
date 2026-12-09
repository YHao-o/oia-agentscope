#!/bin/sh
# 入口连通性与日期条目探测（POSIX sh + curl，不依赖 Python）
# 用法：sh scripts/probe-entry.sh URL [URL ...]
#       sh scripts/probe-entry.sh --file urls.txt   每行一个 URL
# 输出：HTTP码 字节数 日期串数  最后一条日期  URL
# 判定：码 200 且 日期串数 > 0 → 首屏含带日期的条目，可写入「已定位栏目」
#       码 200 但 日期串数 = 0 → 多为前端壳，转接口或渲染，不得记已定位
# 环境：需 curl；UA 可用环境变量 UA 覆盖

UA=${UA:-"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"}
TMO=${TMO:-20}

[ "$1" = "--file" ] && { [ -f "$2" ] || { echo "找不到 $2"; exit 1; }; set -- $(tr -d '\r' < "$2" | grep -v '^#' | grep -v '^$'); }
[ $# -eq 0 ] && { echo "用法：sh scripts/probe-entry.sh URL [...] 或 --file urls.txt"; exit 1; }

for u in "$@"; do
  BODY=$(curl -s -m "$TMO" -A "$UA" -L -w '\n__CODE__%{http_code}' "$u" 2>/dev/null)
  CODE=$(printf '%s' "$BODY" | sed -n 's/.*__CODE__//p' | tail -1)
  HTML=$(printf '%s' "$BODY" | sed '$d')
  BYTES=$(printf '%s' "$HTML" | wc -c | tr -d ' ')
  N=$(printf '%s' "$HTML" | grep -oE '20[0-9]{2}[-./年][0-9]{1,2}[-./月][0-9]{1,2}' | wc -l | tr -d ' ')
  LAST=$(printf '%s' "$HTML" | grep -oE '20[0-9]{2}[-./年][0-9]{1,2}[-./月][0-9]{1,2}' | sort | tail -1)
  printf '%s  b=%-8s d=%-4s last=%-12s %s\n' "$CODE" "$BYTES" "$N" "${LAST:--}" "$u"
done
