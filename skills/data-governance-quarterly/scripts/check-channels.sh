#!/bin/sh
# 渠道表自查（POSIX sh + awk，不依赖 Python）
# 用法：sh scripts/check-channels.sh
# 退出码：0 无错误；1 有 ERROR
# 环境：bash / dash / busybox ash 均可；依赖 awk、sed、sort

DIR=$(cd "$(dirname "$0")/.." && pwd)
CSV="$DIR/references/inspection-channels.csv"
[ -f "$CSV" ] || { echo "找不到渠道表：$CSV"; exit 1; }

OUT=$(sed '1s/^\xEF\xBB\xBF//' "$CSV" \
  | sed 's/^"//; s/"$//; s/","/\t/g' \
  | awk -F'\t' '
    BEGIN{
      split("渠道ID 机构 栏目 入口URL 详情匹配 适用栏目 主题标签 优先级 入口状态 巡检方式 建议频率 访问限制 最后验证日期 筛选提示", H, " ");
      split("1 2 3 6 7 8 9 10 11 12 13", NEED, " ");
      lp["政策要闻"];lp["治理实践"];lp["专家观点"]
      th["金融监管与标准"];th["分类分级与安全评估"];th["跨境与国际规则"];th["公共数据与授权运营"];th["数据资产与产权"];th["可信数据空间与交易"];th["数据基础设施"];th["高质量数据集与AI"];th["数字经济与产业"];th["科技金融"]
      ps["P0"];ps["P1"];ps["P2"]
      st["已读取列表"];st["已定位栏目"];st["栏目待核"];st["不可达"]
      md["列表增量"];md["库内检索"];md["站内检索"];md["浏览器渲染"];md["接口读取"]
      fq["每周"];fq["每两周"];fq["每月"]
      al["静态HTML"];al["需JS渲染"];al["反爬限制"];al["需站内检索"];al["接口可直读"];al["不可达"]
    }
    NR==1{
      if (NF!=14) { print "ERROR 表头列数为 "NF"，应为 14"; next }
      for(i=1;i<=14;i++) if($i!=H[i]) print "ERROR 表头第 "i" 列为「"$i"」，应为「"H[i]"」"
      next
    }
    {
      if (NF!=14) { print "ERROR 第 "NR" 行列数为 "NF"，应为 14"; next }
      id=$1
      for(i in NEED) if($NEED[i]=="") print "ERROR "id" 缺字段「"H[NEED[i]]"」"
      n=split($6,x,";"); for(i=1;i<=n;i++) if(x[i]!="" && !(x[i] in lp)) print "ERROR "id" 适用栏目非法："x[i]
      n=split($7,x,";"); for(i=1;i<=n;i++) if(x[i]!="" && !(x[i] in th)) print "ERROR "id" 主题标签非法："x[i]
      if(!($8 in ps)) print "ERROR "id" 优先级非法："$8
      if(!($9 in st)) print "ERROR "id" 入口状态非法："$9
      if(!($10 in md)) print "ERROR "id" 巡检方式非法："$10
      if(!($11 in fq)) print "ERROR "id" 建议频率非法："$11
      if(!($12 in al)) print "ERROR "id" 访问限制非法："$12
      if($4=="" && !($9=="栏目待核" && $10=="站内检索")) print "ERROR "id" 无入口 URL 且不满足「栏目待核+站内检索」豁免"
      if($9=="不可达" && $12!="不可达") print "提醒  "id" 入口状态为不可达，访问限制未同步"
      if($8=="P0" && $11!="每周") print "提醒  "id" P0 应每周，实为 "$11
      if($8=="P1" && $11=="每月") print "提醒  "id" P1 建议每周或每两周"
      cnt++; if($4!=""){ if($4 in seen){ split(seen[$4],sv,"|"); if(!(sv[2]=="接口读取" && $10=="接口读取")) print "提醒  入口 URL 被多渠共用："id" 与 "sv[1]"（"sv[2]"/"$10"）" } else seen[$4]=id"|"$10 }
      p[$8]++; s[$9]++
    }
    END{
      printf "----\n渠道总数 %d ｜ P0 %d ｜ P1 %d ｜ P2 %d\n", cnt, p["P0"], p["P1"], p["P2"]
      printf "入口状态：已读取列表 %d、已定位栏目 %d、栏目待核 %d、不可达 %d\n", s["已读取列表"], s["已定位栏目"], s["栏目待核"], s["不可达"]
    }')

printf '%s\n' "$OUT"
if ! printf '%s\n' "$OUT" | grep -q '^渠道总数'; then
  echo "结果：解析失败，未产出统计行（检查表头或 awk 环境）"; exit 1
fi
E=$(printf '%s\n' "$OUT" | grep -c '^ERROR')
if [ "$E" -eq 0 ]; then echo "结果：0 错误"; exit 0; fi
echo "结果：$E 处错误"; exit 1
