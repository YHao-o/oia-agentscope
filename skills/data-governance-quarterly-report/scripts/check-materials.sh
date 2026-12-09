#!/bin/sh
# check-materials.sh —— 素材索引 CSV 组稿前自检（只读）
#
# 用法：sh scripts/check-materials.sh <素材索引.csv> [期次]
#   期次可选，如 2027Q1；给出时只统计该期
#
# 检查：列数／ID 唯一／期次格式／栏目与分级枚举／编辑结论标记／日期格式／链接空值／版面容量
# 依赖：POSIX sh + awk + grep + sort。不依赖 Python。

set -u
F=${1:-}
PERIOD=${2:-}
[ -n "$F" ] && [ -f "$F" ] || { echo "用法：sh check-materials.sh <素材索引.csv> [期次]" >&2; exit 2; }

E=0
W=0
say() { printf '%s\n' "$1"; }

EXPECT='素材ID,期次,栏目,条目序号,季报标题,原文标题,发布或活动主体,发布日期,事项或施行日期,文号或标准号,内容概括,关键要点,季报标注来源,原文链接,证据定位,主题标签,价值分级,编辑结论,编排状态,编者按角度,知识库ID,采集渠道ID,采集日期,备注,最后更新'

HDR=$(sed -n '1p' "$F" | tr -d '\r' | sed 's/^\xef\xbb\xbf//')
if [ "$HDR" = "$EXPECT" ]; then
  say "INFO 表头：25 列，顺序正确"
else
  say "ERROR 表头不符（缺列或改名会让取数组错位）"
  say "      实际：$(printf '%s' "$HDR" | cut -c1-100)"
  E=$((E + 1))
fi

# 列数
BADNF=$(sed '1d' "$F" | tr -d '\r' | awk -F',' 'NF!=25{print NR":NF="NF" "$1}')
if [ -z "$BADNF" ]; then say "INFO 列数：全部行 25 列"
else
  say "ERROR 有 $(printf '%s' "$BADNF" | grep -c . || true) 行列数不为 25（字段内含半角逗号）"
  printf '%s\n' "$BADNF" | head -5 | sed 's/^/      /'
  E=$((E + 1))
fi

# 主体统计
STATS=$(sed '1d' "$F" | tr -d '\r' | awk -F',' -v want="$PERIOD" '
  function trim(s) { gsub(/^ +| +$/,"",s); return s }
  {
    for (i = 1; i <= NF; i++) gsub(/["\357\273\277]/,"",$i)
    id = trim($1); q = trim($2)
    if (want != "" && q != want) next
    n++
    if (id in seen) print "ERROR\t素材ID 重复：" id
    seen[id] = 1
    if (q !~ /^[0-9][0-9][0-9][0-9]Q[1-4]$/) print "WARN\t期次不合规：" id " → " q
    col = trim($3)
    if (col != "" && col != "管理动态" && col != "专题研究" && col != "行业新闻洞察") print "WARN\t栏目取值异常：" id " → " col
    g = trim($17)
    if (g != "" && g != "主稿" && g != "简讯" && g != "观察" && g != "待核" && g != "排除") print "WARN\t价值分级异常：" id " → " g
    st = trim($19)
    if (st != "" && st !~ /^(未用|未采用|P[1-5]|0[1-6])$/) print "WARN\t编排状态异常：" id " → " st
    d = trim($8)
    if (d != "" && d !~ /^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]$/) print "WARN\t发布日期格式：" id " → " d
    if (trim($14) == "") nolink++
    if (trim($18) ~ /\[人确\]/) { keep++; if (g == "主稿") zhu++; if (g == "简讯") jian++; if (g == "观察") guan++ }
    if (trim($18) ~ /\[放弃\]/) give++
    if (trim($18) ~ /\[入KB\]/) kb++
    if (trim($18) == "") blank++
    if (trim($3) == "管理动态" && trim($18) ~ /\[人确\]/) m1++
    if (trim($3) == "行业新闻洞察" && trim($18) ~ /\[人确\]/) m3++
  }
  END {
    printf "SUM\t%d\t%d\t%d\t%d\t%d\t%d\t%d\t%d\t%d\t%d\t%d\n", n+0, keep+0, zhu+0, jian+0, guan+0, give+0, kb+0, blank+0, nolink+0, m1+0, m3+0
  }')

ISSUES=$(printf '%s\n' "$STATS" | grep -E '^(ERROR|WARN)')
if [ -z "$ISSUES" ]; then
  say "INFO 字段取值：无异常"
else
  NE=$(printf '%s' "$ISSUES" | grep -c '^ERROR' || true)
  NW=$(printf '%s' "$ISSUES" | grep -c '^WARN' || true)
  printf '%s\n' "$ISSUES" | head -10 | awk -F'\t' '{printf "      %-5s %s\n", $1, $2}'
  E=$((E + NE)); W=$((W + NW))
fi

SUM=$(printf '%s\n' "$STATS" | grep '^SUM' | head -1)
N=$(printf '%s' "$SUM" | cut -f2)
KEEP=$(printf '%s' "$SUM" | cut -f3)
ZHU=$(printf '%s' "$SUM" | cut -f4)
JIAN=$(printf '%s' "$SUM" | cut -f5)
GUAN=$(printf '%s' "$SUM" | cut -f6)
GIVE=$(printf '%s' "$SUM" | cut -f7)
KB=$(printf '%s' "$SUM" | cut -f8)
BLANK=$(printf '%s' "$SUM" | cut -f9)
NOLINK=$(printf '%s' "$SUM" | cut -f10)
M1=$(printf '%s' "$SUM" | cut -f11)
M3=$(printf '%s' "$SUM" | cut -f12)

say "INFO 规模：$N 条（${PERIOD:-全部期次}）"
say "INFO 人工已确认：[人确] $KEEP ／ [放弃] $GIVE ／ [入KB] $KB ／ 未表态 $BLANK"
say "INFO 已确认分级：主稿 $ZHU ／ 简讯 $JIAN ／ 观察 $GUAN"
say "INFO 栏目分布：管理动态 $M1 ／ 行业新闻洞察 $M3"

if [ "$KEEP" -eq 0 ]; then
  say "ERROR 没有 [人确] 条目，无法组稿（季报只写人工确认的素材）"
  E=$((E + 1))
fi
if [ "$M1" -lt 2 ]; then
  say "WARN 管理动态仅 $M1 条，P1 三条版式需要 3 条（不足时可减条，但全年应尽量满版）"
  W=$((W + 1))
fi
if [ "$M3" -lt 3 ]; then
  say "WARN 行业新闻洞察仅 $M3 条，P5 需要 2 条主稿 + 3 张小卡"
  W=$((W + 1))
fi
if [ "$NOLINK" -gt 0 ]; then
  say "WARN $NOLINK 条缺原文链接，进刊须在来源行标「待核实」并双处标注"
  W=$((W + 1))
fi

say "——"
if [ "$E" -gt 0 ]; then say "结果：ERROR $E ／ WARN $W —— 不可组稿"; exit 1; fi
say "结果：ERROR 0 ／ WARN $W —— 可组稿"
exit 0
