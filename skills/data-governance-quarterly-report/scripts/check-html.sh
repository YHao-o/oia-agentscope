#!/bin/sh
# check-html.sh —— 季报成品自检（只读）
#
# 用法：sh scripts/check-html.sh <成品.html> [a4|accordion]
# 不传类型时按是否存在 class="sheet" 自动判断。
#
# 检查 8 项：页数／标签平衡／禁用词／占位符／外链资源／空链接／来源行／可编辑残留
# 依赖：POSIX sh + grep + awk。不依赖 Python。

set -u
F=${1:-}
[ -n "$F" ] && [ -f "$F" ] || { echo "用法：sh check-html.sh <成品.html> [a4|accordion]" >&2; exit 2; }
KIND=${2:-}
if [ -z "$KIND" ]; then
  if grep -q 'class="sheet"' "$F"; then KIND=accordion; else KIND=a4; fi
fi

E=0
W=0
say() { printf '%s\n' "$1"; }

# 1. 页数
cnt() { grep -o "$1" "$F" 2>/dev/null | wc -l | tr -d ' '; }
PAGE=$(cnt '<div class="page')
PANEL=$(cnt 'class="panel')
SHEET=$(cnt 'class="sheet"')
if [ "$KIND" = "a4" ]; then
  if [ "$PAGE" -eq 5 ]; then say "INFO 页数：A4 5 页"
  else say "ERROR 页数：A4 应为 5 页，实际 $PAGE"; E=$((E + 1)); fi
else
  if [ "$SHEET" -eq 2 ] && [ "$PANEL" -eq 6 ]; then say "INFO 页数：2 张纸 / 6 面板"
  else say "ERROR 风琴折应为 2 张纸 6 面板，实际 $SHEET / $PANEL"; E=$((E + 1)); fi
fi

# 2. div 标签平衡
ODO=$(grep -o '<div' "$F" | wc -l)
CDC=$(grep -o '</div>' "$F" | wc -l)
if [ "$ODO" -eq "$CDC" ]; then say "INFO 标签：<div> $ODO / </div> $CDC 平衡"
else say "ERROR 标签不平衡：<div> $ODO / </div> $CDC（会导致整页被包进上一页）"; E=$((E + 1)); fi

# 3. 禁用词（指南第八节：面向编辑／制作的说明文字）
BAD=$(grep -oE '标题加一句话|编者按·一句话|统计口径|打印说明|阅读提示|折叠说明|本册为概览版|详见同期完整版|风琴折' "$F" | sort | uniq -c | sort -rn)
if [ -z "$BAD" ]; then say "INFO 禁用词：无"
else
  say "ERROR 成品含面向编辑的说明文字："
  printf '%s\n' "$BAD" | sed 's/^/      /'
  E=$((E + 1))
fi

# 4. 占位符
PH=$(cnt '【填写\|【原文链接\|【M\.DD】\|【标签】\|【步骤】')
if [ "$PH" -eq 0 ]; then say "INFO 占位符：已全部替换"
else say "ERROR 残留占位符 $PH 处"; E=$((E + 1)); fi

# 5. 外链资源（样式与脚本必须内联）
EXT=$(cnt '<link[^>]*href=\|<script[^>]*src=')
if [ "$EXT" -eq 0 ]; then say "INFO 资源：全部内联"
else say "ERROR 存在外部资源引用 $EXT 处（离线打不开）"; E=$((E + 1)); fi

# 6. 空链接
EMPTY=$(cnt 'href=""\|href="【')
if [ "$EMPTY" -eq 0 ]; then say "INFO 链接：无空值"
else say "WARN 空链接 $EMPTY 处，须补或标注待核实"; W=$((W + 1)); fi

# 7. 来源行
SRC=$(cnt 'class="src"')
if [ "$KIND" = "a4" ]; then
  if [ "$SRC" -ge 4 ]; then say "INFO 来源行：$SRC 处"
  else say "WARN 来源行仅 $SRC 处（P1 三条 + P5 两条，预期 ≥5）"; W=$((W + 1)); fi
else
  say "INFO 来源：风琴折以第 05 面板统一列出，$SRC 处内嵌来源行"
fi

# 8. 可编辑残留
CEO=$(cnt 'contenteditable="true"\|class="editable"')
if [ "$CEO" -eq 0 ]; then say "INFO 可编辑属性：已清除"
else say "WARN 残留可编辑属性 $CEO 处，打印虽隐藏但屏幕可见浅黄底"; W=$((W + 1)); fi

# 9. 期号与页脚
PERIOD=$(grep -oE '20[0-9]{2} 年第 [0-9一二三四] 期' "$F" | head -1)
if [ -n "$PERIOD" ]; then say "INFO 期号：已填（$PERIOD）"
else say "WARN 未识别到期号，检查页眉是否仍为占位"; W=$((W + 1)); fi

say "——"
if [ "$E" -gt 0 ]; then say "结果：ERROR $E ／ WARN $W —— 不可交付"; exit 1; fi
say "结果：ERROR 0 ／ WARN $W —— 可交付（仍需导出 PDF 核对页数与真实高度）"
exit 0
