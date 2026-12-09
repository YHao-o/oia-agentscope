#!/bin/sh
# assign-id.sh —— 按「收录年 + 当年流水」分配下一个知识库 ID
#
# 用法：
#   sh scripts/assign-id.sh                 # 自动定位 ../公开制度规范和文件/数据治理知识库
#   sh scripts/assign-id.sh <知识库目录>
#   KB_DIR=<知识库目录> sh scripts/assign-id.sh
#
# 输出：一行 DG-YYYY-NNN（可直接赋值使用），诊断信息走 stderr。
# 依赖：POSIX sh + awk + sed + sort。不依赖 Python。

set -u

KB=${1:-${KB_DIR:-../公开制度规范和文件/数据治理知识库}}
CSV="$KB/索引表.csv"

if [ ! -f "$CSV" ]; then
  echo "ERROR 找不到索引表：$CSV" >&2
  echo "       请在项目根执行，或显式传入知识库目录。" >&2
  exit 2
fi

YEAR=$(date +%Y)

# 只认 ID 形如 DG-<当年>-NNN；跳表头；去 CR；去 BOM 与引号
MAX=$(sed '1d' "$CSV" | tr -d '\r' | awk -F',' -v y="$YEAR" '
  {
    id = $1
    gsub(/["\357\273\277]/, "", id)
    if (id ~ ("^DG-" y "-[0-9][0-9][0-9]$")) {
      n = substr(id, length(id) - 2) + 0
      if (n > m) m = n
      c++
    }
  }
  END { printf "%d %d", m + 0, c + 0 }
')

NEXT_N=$(echo "$MAX" | awk '{print $1}')
COUNT=$(echo "$MAX" | awk '{print $2}')
NEXT_N=$((NEXT_N + 1))

if [ "$NEXT_N" -gt 999 ]; then
  echo "ERROR $YEAR 年流水已到 999，需与人工确认编号方案" >&2
  exit 3
fi

echo "当前 $YEAR 年已有 $COUNT 条，最大流水 $((NEXT_N - 1))，下一个为 $NEXT_N" >&2
printf "DG-%s-%03d\n" "$YEAR" "$NEXT_N"
