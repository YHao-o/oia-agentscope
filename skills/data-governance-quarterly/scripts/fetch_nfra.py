# -*- coding: utf-8 -*-
"""国家金融监督管理总局政策文件直读。

官网列表页由 Angular 动态加载，纯抓取只得空壳；实际数据由 /cbircweb/DocInfo/* 提供，
可直读。本脚本按时间窗拉取列表，并可据 docId 取正文与附件，替代浏览器渲染。

用法：
  python fetch_nfra.py --start 2026-11-01 --end 2026-11-19
  python fetch_nfra.py --start 2026-11-01 --org          # 派出机构文件
  python fetch_nfra.py --doc 1277241                     # 取单篇正文
  python fetch_nfra.py --start 2026-01-01 --out nfra.csv
"""
import argparse
import csv
import html as htmllib
import json
import re
import sys
import urllib.request
from datetime import date

BASE = "https://www.nfra.gov.cn/cbircweb"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
DETAIL = "https://www.nfra.gov.cn/cn/view/pages/ItemDetail.html?docId={docId}&itemId={itemId}&generaltype=0"

ITEMS = {
    "928": "政策规章规范性文件",
    "927": "法律法规",
    "4214": "规章",
    "4215": "行政规范性文件",
    "4216": "其他文件",
}


def get(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": "https://www.nfra.gov.cn/"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def day(s):
    m = re.match(r"(\d{4}-\d{2}-\d{2})", (s or "").strip())
    return m.group(1) if m else ""


def strip_html(h):
    h = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", h or "", flags=re.S | re.I)
    h = re.sub(r"<!--.*?-->", " ", h, flags=re.S)
    h = re.sub(r"<[^>]+>", " ", h)
    h = h.replace("&nbsp;", " ").replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    h = htmllib.unescape(h)
    h = re.sub(r"\s+", " ", h).strip()
    # Word/WPS 导出常带元数据头（作者名、Word 版本号等），截到首个条款标记
    m = re.search(r"第[一二三四五六七八九十百]{1,3}[章条]", h[:600])
    if m and m.start() > 0:
        h = h[m.start():]
    return h


def list_docs(item_id, start, end, max_pages=40, org=False):
    rows, pages, oldest, total = [], 0, None, None
    while pages < max_pages:
        pages += 1
        if org:
            url = "%s/DocInfo/SelectOrgDocByItemId?pageIndex=%d&pageSize=18" % (BASE, pages)
        else:
            url = ("%s/DocInfo/SelectDocByItemIdAndChild?itemId=%s&pageSize=18"
                   "&pageIndex=%d&orderBy=builddate" % (BASE, item_id, pages))
        d = get(url)
        if d.get("rptCode") != 200:
            print("接口返回 %s：%s" % (d.get("rptCode"), d.get("msg")), file=sys.stderr)
            break
        data = d.get("data") or {}
        total = data.get("total", total)
        batch = data.get("rows") or []
        if not batch:
            break
        hit_end = bool(batch) and all(day(r.get("publishDate")) and day(r.get("publishDate")) < start
                                     for r in batch)
        for r in batch:
            pd = day(r.get("publishDate"))
            if not oldest or (pd and pd < oldest):
                oldest = pd
            if pd and start <= pd <= end:
                rows.append(r)
        if hit_end or len(batch) < 18:
            break
    return rows, pages, oldest, total


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start")
    ap.add_argument("--end")
    ap.add_argument("--item", default="928", help="栏目 ID，逗号分隔；默认 928 政策规章规范性文件")
    ap.add_argument("--org", action="store_true", help="改查派出机构文件")
    ap.add_argument("--doc", help="按 docId 取单篇正文")
    ap.add_argument("--max-pages", type=int, default=40)
    ap.add_argument("--no-enrich", action="store_true", help="不逐条补文号、发文部门与正文首段")
    ap.add_argument("--out")
    args = ap.parse_args()

    if args.doc:
        d = get("%s/DocInfo/SelectByDocId?docId=%s" % (BASE, args.doc))
        r = d.get("data") or {}
        if isinstance(r, list):
            r = r[0] if r else {}
        body = strip_html(r.get("docClob") or "")
        print("标题：%s" % (r.get("docSubtitle") or r.get("docTitle")))
        print("文号：%s" % (r.get("documentNo") or "（未见文号）"))
        print("发布：%s ｜ 部门：%s" % (r.get("publishDate"), r.get("docSource")))
        print("附件：%s" % (r.get("pdfFileUrl") or r.get("docFileUrl") or "无"))
        print("正文：%d 字" % len(body))
        print("开头：%s" % body[:400])
        return 0

    today = date.today().isoformat()
    start = args.start or today
    end = args.end or today
    if start > end:
        print("起始日晚于截止日", file=sys.stderr)
        return 1

    item_ids = [s.strip() for s in args.item.split(",") if s.strip()]
    out_rows, summary = [], []
    for iid in item_ids if not args.org else ["org"]:
        rows, pages, oldest, total = list_docs(iid, start, end, args.max_pages, args.org)
        name = "派出机构文件" if iid == "org" else ITEMS.get(iid, iid)
        covered = bool(oldest) and oldest < start
        summary.append((name, pages, oldest, total, len(rows), covered))
        for r in rows:
            out_rows.append({
                "渠道ID": "nfra-org" if iid == "org" else "nfra-open",
                "栏目": name,
                "标题": r.get("docSubtitle") or r.get("docTitle"),
                "文号": r.get("documentNo") or "",
                "发文部门": r.get("docSource") or "",
                "发布日期": day(r.get("publishDate")),
                "docId": r.get("docId"),
                "详情URL": DETAIL.format(docId=r.get("docId"), itemId=r.get("itemId") or iid),
                "附件URL": r.get("pdfFileUrl") or r.get("docFileUrl") or "",
                "正文首段": "",
            })

    seen, uniq = set(), []
    for r in out_rows:
        if r["docId"] in seen:
            continue
        seen.add(r["docId"])
        uniq.append(r)
    uniq.sort(key=lambda x: (x["发布日期"], str(x["docId"])), reverse=True)

    if not args.no_enrich:
        for r in uniq:
            try:
                d = get("%s/DocInfo/SelectByDocId?docId=%s" % (BASE, r["docId"]))
                det = d.get("data") or {}
                if isinstance(det, list):
                    det = det[0] if det else {}
                r["文号"] = det.get("documentNo") or r["文号"]
                r["发文部门"] = det.get("docSource") or r["发文部门"]
                r["附件URL"] = r["附件URL"] or det.get("pdfFileUrl") or det.get("docFileUrl") or ""
                r["正文首段"] = strip_html(det.get("docClob") or "")[:160]
            except Exception as e:  # 单条失败不影响整轮
                print("补文号失败 docId=%s：%s" % (r["docId"], e), file=sys.stderr)

    cols = ["渠道ID", "栏目", "标题", "文号", "发文部门", "发布日期", "docId", "详情URL", "附件URL", "正文首段"]
    if args.out:
        with open(args.out, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            w.writerows(uniq)

    for name, pages, oldest, total, n, covered in summary:
        print("【%s】读 %d 页 ｜ 库内共 %s 条 ｜ 已读到最旧 %s ｜ 窗口内 %d 条 ｜ 覆盖完整：%s"
              % (name, pages, total, oldest or "-", n, "是" if covered else "否"))
    print("窗口 %s ~ %s ｜ 去重后 %d 条%s"
          % (start, end, len(uniq), ("｜已写出 " + args.out) if args.out else ""))
    if not uniq:
        print("窗口内无条目。若覆盖完整，可登记「已检查无更新」；覆盖不完整则记待核。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
