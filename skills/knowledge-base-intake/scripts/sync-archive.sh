#!/bin/sh
# sync-archive.sh —— 按索引表把原件同步到「分类存档」镜像目录（幂等）
#
# 用法：
#   sh scripts/sync-archive.sh                  # 同步已有行
#   sh scripts/sync-archive.sh --skeleton       # 先按词表补齐 12 一级 / 72 二级目录骨架，再同步
#   sh scripts/sync-archive.sh <知识库目录> [--skeleton]
#
# 特性：已存在的副本跳过，不覆盖、不删除；原件只读。
# 依赖：POSIX sh + awk + sed + cp + mkdir。不依赖 Python。

set -u

KB=""
SKEL=0
for a in "$@"; do
  case "$a" in
    --skeleton) SKEL=1 ;;
    *) KB="$a" ;;
  esac
done
[ -n "$KB" ] || KB=${KB_DIR:-../公开制度规范和文件/数据治理知识库}

CSV="$KB/索引表.csv"
TAX="$KB/分类体系.md"
ARCH="$KB/分类存档"
ROOT=$(cd "$KB/.." 2>/dev/null && pwd)

[ -f "$CSV" ] || { echo "ERROR 找不到索引表：$CSV" >&2; exit 2; }
[ -f "$TAX" ] || { echo "ERROR 找不到词表：$TAX" >&2; exit 2; }
mkdir -p "$ARCH"

# ---------- 目录骨架 ----------
if [ "$SKEL" -eq 1 ]; then
  N1=0; N2=0; L1CODE=""; L1DIR=""
  while IFS= read -r line; do
    case "$line" in
      '### '*)
        # 形如：### E 数据标准 ★（DCMM 第 10 章，数据标准部核心域）
        h=$(printf '%s' "$line" | sed 's/^### *//')
        code=$(printf '%s' "$h" | cut -c1)
        name=$(printf '%s' "$h" | cut -c3- | sed 's/（.*//; s/(.*//; s/★//g; s/[[:space:]]*$//')
        case "$code" in
          [A-Z]) L1CODE=$code
                 L1DIR="$ARCH/${code}_${name}"
                 mkdir -p "$L1DIR" && N1=$((N1 + 1)) ;;
        esac ;;
      '| '*)
        # 形如：| A01 | 数据战略规划 | ... |
        c2=$(printf '%s' "$line" | sed -n 's/^| *\([A-Z][0-9][0-9]\) *|.*/\1/p')
        [ -n "$c2" ] || continue
        n2=$(printf '%s' "$line" | awk -F'|' '{gsub(/^ +| +$/,"",$3); print $3}')
        [ -n "$n2" ] || continue
        [ -n "$L1DIR" ] && mkdir -p "$L1DIR/${c2}_${n2}" && N2=$((N2 + 1)) ;;
    esac
  done < "$TAX"
  echo "INFO 目录骨架：一级 $N1 个，二级 $N2 个"
fi

# ---------- 同步副本 ----------
STATS=$(sed '1d' "$CSV" | tr -d '\r' | awk -F',' '
  {
    for (i = 1; i <= NF; i++) gsub(/["\357\273\277]/, "", $i)
    id = $1; c1 = $9; n1 = $10; c2 = $11; n2 = $12; p = $21
    if (c1 == "" || c2 == "" || p == "") { print "SKIP\t" id "\t字段不全"; next }
    gsub(/[\/\\:*?"<>|]/, "_", n1); gsub(/[\/\\:*?"<>|]/, "_", n2)
    print "ROW\t" id "\t" c1 "_" n1 "/" c2 "_" n2 "\t" p
  }')

NEW=0; SKIP=0; MISS=0; BAD=0

printf '%s\n' "$STATS" | while IFS='	' read -r kind id sub path; do
  [ "$kind" = "ROW" ] || continue
  src="$ROOT/$path"
  dst="$ARCH/$sub/$(basename "$path")"
  if [ ! -f "$src" ]; then
    echo "MISS	$id	$path"
  elif [ -f "$dst" ]; then
    echo "SKIP	$id	$dst"
  else
    mkdir -p "$ARCH/$sub" && cp "$src" "$dst" 2>/dev/null && echo "NEW	$id	$dst" || echo "BAD	$id	$dst"
  fi
done > /tmp/_syn.$$

NEW=$(grep -c '^NEW' /tmp/_syn.$$ || true)
SKIP=$(grep -c '^SKIP' /tmp/_syn.$$ || true)
MISS=$(grep -c '^MISS' /tmp/_syn.$$ || true)
BAD=$(grep -c '^BAD' /tmp/_syn.$$ || true)

grep '^MISS' /tmp/_syn.$$ | head -5 | awk -F'\t' '{print "      ERROR 原件缺失 " $2 "：" $3}'
grep '^BAD'  /tmp/_syn.$$ | head -5 | awk -F'\t' '{print "      ERROR 复制失败 " $2 "：" $3}'
grep '^SKIP' /tmp/_syn.$$ | head -3 | awk -F'\t' '{print "      跳过（已存在）" $2}'

echo "INFO 分类存档：新增副本 $NEW，已存在跳过 $SKIP，原件缺失 $MISS，复制失败 $BAD"
rm -f /tmp/_syn.$$

if [ "$MISS" -gt 0 ] || [ "$BAD" -gt 0 ]; then
  echo "结果：需处理 $((MISS + BAD)) 项"
  exit 1
fi
echo "结果：存档与索引一致"
exit 0
