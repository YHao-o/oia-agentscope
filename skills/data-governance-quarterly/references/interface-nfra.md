# 金融监管总局接口契约

官网列表页是 Angular 壳，纯抓取只得到空 HTML。数据由 `/cbircweb/DocInfo/*` 返回 JSON。
本节给出接口参数与无 Python 环境下的取数方法。**不要抓 HTML 当覆盖证据。**

## 栏目 ID

| itemId | 栏目 | 实测条数 |
|---|---|---|
| 928 | 政策规章规范性文件 | 1927 |
| 927 | 法律法规 | 以接口返回为准 |
| 4214 | 规章 | 政策法规子栏 |
| 4215 | 行政规范性文件 | 政策法规子栏 |
| 4216 | 其他文件 | 政策法规子栏 |

栏目树查询：`/DocInfo/SelectItemAndDocByItemPId?itemId=4213` 返回总览及其子栏目。

## 三个接口

| 用途 | 路径 | 关键参数 |
|---|---|---|
| 列表 | `/DocInfo/SelectDocByItemIdAndChild` | `itemId`、`pageIndex`（从 1 起）、`pageSize`（上限 20）、`orderBy=builddate` |
| 派出机构 | `/DocInfo/SelectOrgDocByItemId` | `pageIndex`、`pageSize` |
| 单篇 | `/DocInfo/SelectByDocId` | `docId` |

基址 `https://www.nfra.gov.cn/cbircweb`。列表返回 `data.total`（库内总数）与 `data.rows[]`，每行含
`docId`、`docSubtitle`（标题）、`publishDate`、`itemId`。单篇额外返回 `docClob`（正文 HTML）、
`documentNo`（文号）、`docSource`（发文司局）、`pdfFileUrl` / `docFileUrl`（附件）。

详情页可读地址：`https://www.nfra.gov.cn/cn/view/pages/ItemDetail.html?docId=<docId>&itemId=<itemId>&generaltype=0`

## 无 Python 环境取数

有 `python3` 时直接用 `scripts/fetch_nfra.py`（见 --help）。没有 Python 时用 curl：

```sh
B=https://www.nfra.gov.cn/cbircweb
UA="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"

# 第一页，看库内总数与最新日期
curl -s -m 25 -A "$UA" "$B/DocInfo/SelectDocByItemIdAndChild?itemId=928&pageSize=20&pageIndex=1&orderBy=builddate"

# 取单篇正文与文号
curl -s -m 25 -A "$UA" "$B/DocInfo/SelectByDocId?docId=1279049"
```

有 `jq` 时按字段取：
```sh
curl -s -A "$UA" "$B/DocInfo/SelectDocByItemIdAndChild?itemId=928&pageSize=20&pageIndex=1&orderBy=builddate" \
  | jq -r '.data.rows[] | [.publishDate, .docId, .docSubtitle] | @tsv'
```

无 `jq` 时用 sed 粗提（够做窗口初筛，正式引用仍须核正文）：
```sh
curl -s -A "$UA" "$..." \
  | tr ',' '\n' | grep -E '"(publishDate|docId|docSubtitle)"' | sed 's/^ *//'
```

## 覆盖完整性判定

逐页读取直到出现 `publishDate` 早于窗口起点的行，或返回空 `rows`。两条任一满足才算读完窗口。
分页读到 `data.total` 对应的页数上限仍无早于起点的行时，记「窗口未完整覆盖」并写明已读页数。

## 注意

- `docClob` 是 Word 导出的 HTML，开头带作者名与版本号（如 `Administrator 1 42 19167 2052-11.8.2.8506`），
  正文起点按「第X章」「第X条」或首个 `p` 定位，别整段截断当摘要。
- 正文实体 `&#8220;` `&#8221;` 等须还原为中文引号。
- 列表接口不返回文号，需要文号时对入选条目再调一次 `SelectByDocId`。
