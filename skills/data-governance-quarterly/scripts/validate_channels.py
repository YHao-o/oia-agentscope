# -*- coding: utf-8 -*-
"""校验 inspection-channels.csv 及其与另两张底表的外键关系。

用法：python scripts/validate_channels.py [--today 2026-11-19]
退出码：0 无错误；1 有 ERROR。
"""
import argparse
import csv
import datetime as dt
import os
import sys
from collections import Counter

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REF = os.path.join(BASE, "references")

HEADER = ["渠道ID", "机构", "栏目", "入口URL", "详情匹配", "适用栏目", "主题标签",
          "优先级", "入口状态", "巡检方式", "建议频率", "访问限制", "最后验证日期", "筛选提示"]
REQUIRED = ["渠道ID", "机构", "栏目", "适用栏目", "主题标签", "优先级",
            "入口状态", "巡检方式", "建议频率", "访问限制", "最后验证日期"]
ENUMS = {
    "适用栏目": {"政策要闻", "治理实践", "专家观点"},
    "主题标签": {"金融监管与标准", "分类分级与安全评估", "跨境与国际规则", "公共数据与授权运营",
             "数据资产与产权", "可信数据空间与交易", "数据基础设施", "高质量数据集与AI",
             "数字经济与产业", "科技金融"},
    "优先级": {"P0", "P1", "P2"},
    "入口状态": {"已读取列表", "已定位栏目", "栏目待核", "不可达"},
    "巡检方式": {"列表增量", "库内检索", "站内检索", "浏览器渲染", "接口读取"},
    "建议频率": {"每周", "每两周", "每月"},
    "访问限制": {"静态HTML", "需JS渲染", "反爬限制", "需站内检索", "接口可直读", "不可达"},
}
FREQ_BY_PRIORITY = {"P0": {"每周"}, "P1": {"每周", "每两周"}, "P2": {"每周", "每两周", "每月"}}
STALE_DAYS = 120

errors, warns = [], []


def load(name):
    path = os.path.join(REF, name)
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--today", default=None, help="校验基准日 YYYY-MM-DD，默认今天")
    args = ap.parse_args()
    today = dt.date.fromisoformat(args.today) if args.today else dt.date.today()

    path = os.path.join(REF, "inspection-channels.csv")
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        header = next(reader)
        rows = [dict(zip(header, r)) for r in reader]

    if header != HEADER:
        errors.append("表头与约定不一致：%s" % "、".join(
            "%s->%s" % (a, b) for a, b in zip(HEADER, header) if a != b) or "列数不符")

    ids = [r.get("渠道ID", "").strip() for r in rows]
    for cid, n in Counter(ids).items():
        if n > 1:
            errors.append("渠道 ID 重复：%s（%d 次）" % (cid, n))
    dup = {}
    for r in rows:
        u = (r.get("入口URL") or "").strip()
        if u:
            dup.setdefault(u, []).append(r)
    for url, group in dup.items():
        if len(group) > 1 and not all((r.get("巡检方式") or "") == "接口读取" for r in group):
            warns.append("入口 URL 被 %d 个渠道共用：%s" % (len(group), url))

    for i, r in enumerate(rows, start=2):
        cid = r.get("渠道ID") or "第%d行" % i
        for col in REQUIRED:
            if not (r.get(col) or "").strip():
                errors.append("%s 缺字段「%s」" % (cid, col))
        for col, allowed in ENUMS.items():
            raw = (r.get(col) or "").strip()
            if not raw:
                continue
            parts = [p.strip() for p in raw.split(";") if p.strip()] if col in ("适用栏目", "主题标签") else [raw]
            for p in parts:
                if p not in allowed:
                    errors.append("%s 的「%s」含非法值：%s" % (cid, col, p))
        url = (r.get("入口URL") or "").strip()
        method = (r.get("入口状态") or "").strip()
        if not url and not (method == "栏目待核" and (r.get("巡检方式") or "") == "站内检索"):
            errors.append("%s 无入口 URL，且不满足「栏目待核 + 站内检索」的豁免条件" % cid)
        if (r.get("入口状态") or "") == "不可达" and (r.get("访问限制") or "") != "不可达":
            warns.append("%s 入口状态为不可达，但访问限制未同步" % cid)
        pri = (r.get("优先级") or "").strip()
        freq = (r.get("建议频率") or "").strip()
        if pri in FREQ_BY_PRIORITY and freq and freq not in FREQ_BY_PRIORITY[pri]:
            warns.append("%s 优先级 %s 与频率 %s 不匹配" % (cid, pri, freq))
        d = (r.get("最后验证日期") or "").strip()
        if d:
            try:
                age = (today - dt.date.fromisoformat(d)).days
                if age > STALE_DAYS and (r.get("入口状态") or "") != "已读取列表":
                    warns.append("%s 最后验证已 %d 天，建议重新实测" % (cid, age))
                if age < 0:
                    errors.append("%s 最后验证日期晚于基准日：%s" % (cid, d))
            except ValueError:
                errors.append("%s 最后验证日期格式错误：%s" % (cid, d))

    known = set(ids)
    for name, cols in (("policy-sources.csv", ("历史详情归属渠道ID", "可补查渠道ID")),
                       ("historical-channel-map.csv", ("详情归属渠道ID", "可补查渠道ID"))):
        for row in load(name):
            for col in cols:
                for ref in [p.strip() for p in (row.get(col) or "").split(";") if p.strip()]:
                    if ref not in known:
                        errors.append("%s 引用了不存在的渠道 ID：%s" % (name, ref))

    by_pri = Counter(r.get("优先级", "") for r in rows)
    by_state = Counter(r.get("入口状态", "") for r in rows)
    by_theme = Counter(t.strip() for r in rows for t in (r.get("主题标签") or "").split(";") if t.strip())

    print("渠道总数 %d ｜ P0 %d ｜ P1 %d ｜ P2 %d" % (len(rows), by_pri["P0"], by_pri["P1"], by_pri["P2"]))
    print("入口状态：" + "、".join("%s %d" % (k, v) for k, v in by_state.most_common()))
    print("主题覆盖：" + "、".join("%s %d" % (k, v) for k, v in by_theme.most_common()))
    missing = ENUMS["主题标签"] - set(by_theme)
    if missing:
        warns.append("无渠道承载的主题：" + "、".join(sorted(missing)))
    read_ok = sum(1 for r in rows if r.get("入口状态") == "已读取列表")
    print("已真正读通列表的渠道：%d / %d" % (read_ok, len(rows)))

    for w in warns:
        print("WARN  " + w)
    for e in errors:
        print("ERROR " + e)
    print("\n结果：%d 错误，%d 提醒" % (len(errors), len(warns)))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
