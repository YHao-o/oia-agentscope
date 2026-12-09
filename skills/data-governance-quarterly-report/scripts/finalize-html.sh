#!/bin/sh
# finalize-html.sh —— 把母版加工成成品：去说明框、按需摘除编者按、清掉可编辑属性
#
# 用法：
#   sh scripts/finalize-html.sh <输入.html> <输出.html> [plain|editorial]
#
#   plain     无编者按版：整块删除 <!-- ED:START --> … <!-- ED:END --> 之间的内容
#   editorial 有编者按版（默认）：只删标记行，保留编者按
#
# 依赖：POSIX sh + awk + sed。不依赖 Python。

set -u

IN=${1:-}
OUT=${2:-}
MODE=${3:-editorial}

if [ -z "$IN" ] || [ -z "$OUT" ]; then
  echo "用法：sh finalize-html.sh <输入.html> <输出.html> [plain|editorial]" >&2
  exit 2
fi
[ -f "$IN" ] || { echo "ERROR 找不到输入：$IN" >&2; exit 2; }

TMP="${OUT}.tmp.$$"

# 第 1 遍：摘编者按块 + 去说明框
awk -v mode="$MODE" '
  # 编者按块
  /<!-- ED:START -->/ { if (mode == "plain") { skip = 1 } ; next }
  /<!-- ED:END -->/   { if (skip) { skip = 0 } ; next }
  skip { next }

  # 母版顶部使用说明框（单层 div，遇 </div> 结束）
  /<div class="ednote">/ { ed = 1 ; next }
  ed { if ($0 ~ /<\/div>/) { ed = 0 } ; next }

  # 屏幕提示条
  /<div class="hint">/ { hi = 1 }
  hi { if ($0 ~ /<\/div>/) { hi = 0 } ; next }

  { print }
' "$IN" > "$TMP"

# 第 2 遍：清掉可编辑属性，保留 span 结构（不影响排版）
sed 's/ contenteditable="true"//g; s/ class="editable"//g' "$TMP" > "$OUT"
rm -f "$TMP"

REMAIN=$(grep -c '【填写：' "$OUT" 2>/dev/null || true)
EDN=$(grep -c 'ED:START' "$OUT" 2>/dev/null || true)
PAGES=$(grep -c '<div class="page"' "$OUT" 2>/dev/null || true)
CEO=$(grep -c 'contenteditable="true"' "$OUT" 2>/dev/null || true)
EDNOTE=$(grep -c '<div class="ednote">' "$OUT" 2>/dev/null || true)

echo "INFO 模式：$MODE"
echo "INFO 页数：$PAGES（A4 应为 5，风琴折为 0）"
echo "INFO 残留占位符：$REMAIN（应为 0）"
echo "INFO 残留编者按标记：$EDN（应为 0）"
echo "INFO 残留可编辑属性：$CEO（应为 0）"
echo "INFO 残留使用说明框：$EDNOTE（应为 0）"
if [ "$REMAIN" -gt 0 ]; then
  echo "WARN  仍有占位符未替换，成品不可交付"
  exit 1
fi
exit 0
