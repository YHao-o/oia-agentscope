#!/bin/sh
# check-kb.sh —— 知识库存量体检（只读，不修改任何文件）
#
# 用法：
#   sh scripts/check-kb.sh
#   sh scripts/check-kb.sh <知识库目录>
#
# 退出码：0 无 ERROR；1 有 ERROR；2 路径问题。
# 依赖：POSIX sh + awk + sed + grep + sort。不依赖 Python。

set -u

KB=${1:-${KB_DIR:-../公开制度规范和文件/数据治理知识库}}
CSV="$KB/索引表.csv"
TAX="$KB/分类体系.md"
CARDS="$KB/摘要卡"
ROOT=$(cd "$KB/.." 2>/dev/null && pwd)

for f in "$CSV" "$TAX"; do
  [ -f "$f" ] || { echo "ERROR 缺少文件：$f"; exit 2; }
done
[ -d "$CARDS" ] || { echo "ERROR 缺少摘要卡目录：$CARDS"; exit 2; }

E=0
W=0
out() { printf '%s\n' "$1"; }

# ---------- 1. 表头 ----------
EXPECT='ID,文件名称,文号或标准号,发布机构,发布日期,施行日期,发布季度,效力层级,主分类码,主分类名称,二级分类码,二级分类名称,内容体裁,适用对象,业务关联标签,季报栏目适配,适用状态,关联度,文件格式,篇幅,原始相对路径,来源链接,来源类型,核验状态,关联文件ID,入库日期,入库批次,一句话摘要,备注,v1.0分类码,DCMM能力域标签'
ACTUAL=$(sed -n '1p' "$CSV" | tr -d '\r' | sed 's/^\xef\xbb\xbf//')
if [ "$ACTUAL" = "$EXPECT" ]; then
  out "INFO 表头：31 列，顺序正确"
else
  out "ERROR 表头与约定不一致"
  out "      实际：$(printf '%s' "$ACTUAL" | cut -c1-120)"
  E=$((E + 1))
fi

# ---------- 2. 字段数与编码 ----------
BADNF=$(sed '1d' "$CSV" | tr -d '\r' | awk -F',' 'NF!=31{print NR":NF="NF" "$1}')
NFN=$(printf '%s' "$BADNF" | grep -c . || true)
if [ "$NFN" -eq 0 ]; then
  out "INFO 列数：全部行 31 列"
else
  out "ERROR 有 $NFN 行列数不为 31（多为字段内含半角逗号）"
  printf '%s\n' "$BADNF" | head -5 | sed 's/^/      /'
  E=$((E + 1))
fi

# ---------- 3. ID 格式与唯一性 ----------
DUPID=$(sed '1d' "$CSV" | tr -d '\r' | awk -F',' '{gsub(/["\357\273\277]/,"",$1); print $1}' | grep . | sort | uniq -d)
if [ -z "$DUPID" ]; then
  out "INFO ID 唯一性：无重复"
else
  out "ERROR ID 重复：$(printf '%s' "$DUPID" | tr '\n' ' ')"
  E=$((E + 1))
fi

BADID=$(sed '1d' "$CSV" | tr -d '\r' | awk -F',' '{gsub(/["\357\273\277]/,"",$1); print $1}' | grep -vE '^DG-[0-9]{4}-[0-9]{3}$')
if [ -z "$BADID" ]; then
  out "INFO ID 格式：全部符合 DG-YYYY-NNN"
else
  out "WARN ID 格式异常：$(printf '%s' "$BADID" | tr '\n' ' ')"
  W=$((W + 1))
fi

# ---------- 4. 分类码是否在词表内 ----------
L2=$(grep -oE '^\| *[A-Z][0-9]{2} *\|' "$TAX" 2>/dev/null | tr -d '| ' | sort -u | tr '\n' ' ')
L2N=$(printf '%s' "$L2" | wc -w)
if [ "$L2N" -lt 60 ]; then
  out "WARN 从分类体系解析到二级码仅 $L2N 个（预期 72），词表格式可能已变，分类码校验降级"
  W=$((W + 1))
fi

CLASSBAD=$(sed '1d' "$CSV" | tr -d '\r' | awk -F',' -v l2=" $L2 " '
  {
    for (i = 1; i <= NF; i++) gsub(/["\357\273\277]/, "", $i)
    id = $1; c1 = $9; c2 = $11
    if (c1 !~ /^[A-KZ]$/) print "ERROR " id " 主分类码非法：" c1
    else if (c2 == "") print "WARN  " id " 二级分类码为空（须在备注写候选）"
    else {
      if (l2 !~ (" " c2 " ")) print "ERROR " id " 二级码不在词表：" c2
      else if (substr(c2, 1, 1) != c1) print "ERROR " id " 一二级码不一致：" c1 " / " c2
    }
  }')
if [ -z "$CLASSBAD" ]; then
  out "INFO 分类码：全部在词表内，一二级一致"
else
  printf '%s\n' "$CLASSBAD" | sed 's/^/      /'
  E=$((E + $(printf '%s' "$CLASSBAD" | grep -c '^ERROR' || true)))
  W=$((W + $(printf '%s' "$CLASSBAD" | grep -c '^WARN' || true)))
fi

# ---------- 5. 枚举字段 ----------
ENUMBAD=$(sed '1d' "$CSV" | tr -d '\r' | awk -F',' '
  function base(s,   m, p) {
    # 取括注、分隔符之前的主值：兼容「规范性文件（试行）」「待核验；正文待提取」
    m = length(s) + 1
    p = index(s, "（"); if (p > 0 && p < m) m = p
    p = index(s, "(");  if (p > 0 && p < m) m = p
    p = index(s, "；"); if (p > 0 && p < m) m = p
    p = index(s, ";");  if (p > 0 && p < m) m = p
    p = index(s, "／"); if (p > 0 && p < m) m = p
    p = index(s, "/");  if (p > 0 && p < m) m = p
    return substr(s, 1, m - 1)
  }
  BEGIN {
    EFF = "|法律|行政法规|部门规章|规范性文件|指导意见／通知|国家标准|行业标准|团体标准|内部制度|研究报告|观点文章|新闻动态|";
    GEN = "|法律法规|政策文件|标准规范|指引解读|统计制度|专题研究|治理实践案例|专家观点|内部成果速览|";
    STA = "|现行有效|试行|征求意见稿|已修订|已废止|历史参考|";
    REL = "|核心必读|相关参考|背景资料|";
    VER = "|已核验|待核验|待补录链接|存疑|";
  }
  {
    for (i = 1; i <= NF; i++) gsub(/["\357\273\277]/, "", $i)
    id = $1
    f[1] = "效力层级"; f[2] = $8;  f[3] = EFF
    f[4] = "内容体裁"; f[5] = $13; f[6] = GEN
    f[7] = "适用状态"; f[8] = $17; f[9] = STA
    f[10] = "关联度"; f[11] = $18; f[12] = REL
    f[13] = "核验状态"; f[14] = $24; f[15] = VER
    for (k = 1; k <= 15; k += 3) {
      name = f[k]; raw = f[k + 1]; list = f[k + 2]
      if (raw == "") { print "EMPTY\t" name "\t(空)"; continue }
      if (list ~ ("\\|" raw "\\|")) continue
      b = base(raw)
      if (list ~ ("\\|" b "\\|")) continue
      print "BAD\t" name "\t" raw
    }
    st = $23
    if (st == "") print "BAD\t来源类型\t(空)"
  }')

if [ -z "$ENUMBAD" ]; then
  out "INFO 枚举字段：无越界取值"
else
  BADSUM=$(printf '%s\n' "$ENUMBAD" | grep '^BAD' | cut -f2,3 | sort | uniq -c | sort -rn)
  NBAD=$(printf '%s\n' "$BADSUM" | awk '{s += $1} END {print s + 0}')
  EMPTY=$(printf '%s\n' "$ENUMBAD" | grep -c '^EMPTY' || true)
  out "WARN 枚举偏离词表：$NBAD 行，$(( $(printf '%s\n' "$BADSUM" | grep -c . || true) )) 种取值；另有 $EMPTY 处必填为空"
  printf '%s\n' "$BADSUM" | head -10 | awk '{n=$1; $1=""; sub(/^ /,""); printf "      %3d 行  %s\n", n, $0}'
  out "      说明：来源类型不在 T1–T10 词表内，此处只统计空值；其余以 分类体系.md 为准。存量偏离属历史原因，勿静默改值。"
  W=$((W + NBAD + EMPTY))
fi

# ---------- 6. 摘要卡齐套 ----------
MISSCARD=$(sed '1d' "$CSV" | tr -d '\r' | awk -F',' '{gsub(/["\357\273\277]/,"",$1); print $1}' | while read -r id; do
  [ -n "$id" ] && [ ! -f "$CARDS/$id.md" ] && echo "$id"
done)
IDLIST=$(sed '1d' "$CSV" | tr -d '\r' | awk -F',' '{gsub(/["\357\273\277]/,"",$1); print $1}' | grep . | sort)
ORPHAN=$(ls "$CARDS" 2>/dev/null | grep -E '^DG-[0-9]{4}-[0-9]{3}\.md$' | sed 's/\.md$//' | sort | while read -r id; do
  printf '%s\n' "$IDLIST" | grep -qx "$id" || echo "$id"
done)
NCARD=$(ls "$CARDS" 2>/dev/null | grep -cE '^DG-[0-9]{4}-[0-9]{3}\.md$' || true)
NROW=$(printf '%s\n' "$IDLIST" | grep -c . || true)

if [ -z "$MISSCARD" ] && [ -z "$ORPHAN" ]; then
  out "INFO 摘要卡：索引 $NROW 行，卡 $NCARD 张，齐套"
else
  [ -n "$MISSCARD" ] && { out "ERROR 索引有行但缺卡：$(printf '%s' "$MISSCARD" | tr '\n' ' ')"; E=$((E + $(printf '%s' "$MISSCARD" | grep -c . || true))); }
  [ -n "$ORPHAN" ] && { out "WARN  有卡但索引无行（孤儿）：$(printf '%s' "$ORPHAN" | tr '\n' ' ')"; W=$((W + $(printf '%s' "$ORPHAN" | grep -c . || true))); }
fi

# ---------- 7. 原始相对路径存在性 ----------
PATHBAD=$(sed '1d' "$CSV" | tr -d '\r' | awk -F',' '{gsub(/["\357\273\277]/,"",$1); gsub(/["\357\273\277]/,"",$21); print $1 "\t" $21}' | while IFS='	' read -r id p; do
  [ -z "$p" ] && { echo "WARN  $id 原始相对路径为空"; continue; }
  [ -f "$ROOT/$p" ] || echo "ERROR $id 原件不存在：$p"
done)
if [ -z "$PATHBAD" ]; then
  out "INFO 原件路径：全部可定位"
else
  printf '%s\n' "$PATHBAD" | head -8 | sed 's/^/      /'
  E=$((E + $(printf '%s' "$PATHBAD" | grep -c '^ERROR' || true)))
  W=$((W + $(printf '%s' "$PATHBAD" | grep -c '^WARN' || true)))
fi

# ---------- 8. 链接与核验状态 ----------
STATS=$(sed '1d' "$CSV" | tr -d '\r' | awk -F',' '
  {
    for (i = 1; i <= NF; i++) gsub(/["\357\273\277]/, "", $i)
    n++
    if ($22 == "") { nul++; nl = nl " " $1 }
    v = $24; sub(/（.*/, "", v); sub(/\(.*/, "", v)
    if (v == "待核验") { pend++; if ($3 ~ /待核验/) wn++ }
  }
  END { printf "%d\t%d\t%d\t%s", n, nul + 0, pend + 0, nl }')
N=$(printf '%s' "$STATS" | cut -f1)
NUL=$(printf '%s' "$STATS" | cut -f2)
PEND=$(printf '%s' "$STATS" | cut -f3)
NLLIST=$(printf '%s' "$STATS" | cut -f4)

out "INFO 规模：$N 行"
if [ "$NUL" -gt 0 ]; then
  out "WARN 来源链接为空 $NUL 行：$(printf '%s' "$NLLIST" | cut -c1-100)"
  W=$((W + 1))
else
  out "INFO 来源链接：无空值"
fi
if [ "$N" -gt 0 ]; then
  PCT=$((PEND * 100 / N))
  out "WARN 待核验 $PEND 行（$PCT%）"
  [ "$PCT" -ge 30 ] && out "      建议先核验近三年 + 核心必读，再处理历史行"
  W=$((W + 1))
fi

# ---------- 汇总 ----------
out "——"
if [ "$E" -gt 0 ]; then
  out "结果：ERROR $E ／ WARN $W —— 需修复后才能入库"
  exit 1
else
  out "结果：ERROR 0 ／ WARN $W —— 可用于入库"
  exit 0
fi
