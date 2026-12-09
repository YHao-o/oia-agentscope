# 版式规范：三种成品

三份成品共用一套 CSS，**只换内容与结构块**。改样式等于改三种版式，不要在单个文件里调色。

| 成品 | 模板 | 用途 | 页面 |
|---|---|---|---|
| 无编者按版 | `assets/templates/a4-master.html` ＋ `finalize-html.sh plain` | 正式成品，事实型读者 | A4 竖版 5 页 |
| 有编者按版 | 同上 ＋ `finalize-html.sh editorial` | 正式成品，带判断与建议 | A4 竖版 5 页 |
| 风琴折册子 | `assets/templates/accordion-master.html` | 领导概览、可折可摊 | A4 横版 2 张 / 6 面板 |

样式基准见 `assets/examples/` 下三份 2026Q3 成品。**先看成品再改模板**，不要凭记忆写样式。

## 一、A4 五页版

尺寸 794×1123px（210×297mm），打印按 210×296.8mm。每页结构固定：

```
<div class="page">                        ← P1/P5；P3/P4 为 class="page poster"
  <div class="partmark">…PART 0n…</div>
  <div class="runhead"><div class="l">数据治理动态　<b>YYYY 年第 n 期</b></div><div class="r">栏目名</div></div>
  <div class="kicker"><span class="num">01</span>…<h1>栏目名</h1></div>
  <p class="deck">导语一句</p>
  <div class="stories">…<article class="story issued">…</article>…</div>
  <div class="runfoot"><span>中央国债登记结算有限责任公司 · 数据与标准部</span><span class="pageno">— 1 —</span></div>
</div>
```

### 页面分工

| 页 | 内容 | 关键类 |
|---|---|---|
| P1 | 管理动态：导语 + 三条制度动态，各带状态签、适用对象条、来源行 | `.story` `.story.issued/.future/.draft` `.scope` `.src` |
| P2 | 专题研究主篇：左侧大标题＋正文，右侧深蓝要点框，办理流程条，落地小条 | `.lead-grid` `.lead` `.sidebox` `.flow` `.brief` |
| P3 | 专题研究（上）：研究摘要＋卡片网格＋对比表 | `.poster` `.poster-abstract` `.poster-card` `.poster-grid` |
| P4 | 专题研究（下）：实施路径＋岗位分工表＋台账要点 | 同上 |
| P5 | 行业新闻洞察：两条主稿＋三张小卡 | `.story` `.trio` `.mini` |

### 状态签与左边线

`story` 的三种状态决定左侧竖线与序号底色：

- `issued` 深蓝 → 已发布／已实施
- `future` 红 → 待实施、征求意见、即将生效
- `draft` 灰 → 征求意见稿、起草中

状态签文字写**具体日期**（`9 月 1 日实施`），不写"即将实施"。

### 编者按块（可拆装）

模板里 5 处编者按被 `<!-- ED:START -->` / `<!-- ED:END -->` 包住：

- P1 三条各一条（非 compact）
- P2 一条（主篇）
- P5 一条（`class="editorial compact"`，放在 `.stories` 之后、`.sect` 之前）
- **P3／P4 不加**（指南 5.3）

生成无编者按版时由脚本整块删除，不要手工删——手工容易漏掉外层 div 造成标签失衡。

### 版面容量（实测基准）

| 位置 | 容量 | 超出表现 |
|---|---|---|
| P1 单条 story | 标题 1 行（≤22 字）＋正文 120–160 字＋适用对象 1 行 | 第 4 条会被挤到下页或压扁 |
| P2 主篇正文 | 3 段，每段 90–120 字 | 超出把流程条顶出页面 |
| P3／P4 卡片 | 每页 4–5 个 `poster-card`，单卡 3–5 行 | 超出最后一张被裁切 |
| P5 主稿 | 2 条，每条 110–140 字；小卡 3 张，每张 70–90 字 | 超出小卡高度不足、来源行贴边 |

2026Q3 实测真实内容高度：1095／1106／994／1004／1014px（页高 1123，留 17–129px 余量）。

## 二、风琴折领导概览版

`297mm×210mm` 横向，三栏严格 `99mm/99mm/99mm`，每栏 `210mm` 高；正反同位置（99mm、198mm）虚线折痕；正面 01→02→03，反面 04→05→06。

| 面板 | 内容 | 容量 |
|---|---|---|
| 01 | 封面＋目录：刊名、季度、一句话总览、三块目录各 3 条 | 目录每块 3 条，每条 ≤18 字 |
| 02 | 管理动态：3 条「事实式标题＋一句话」＋1 条编者按 | 每条 60–90 字 |
| 03 | 专题研究：2–3 条＋流程条＋1 条编者按 | 每条 80–110 字 |
| 04 | 行业新闻洞察：3 条＋1 条编者按 | 每条 60–90 字 |
| 05 | 时间节点与出处：时间线（6–7 条）+ 出处（5–6 条） | 施行日 `.key` 红点 |
| 06 | 封底：一句总判断＋三句话 | 三句各 ≤30 字 |

打印：双面、沿短边翻转、A4、边距无、勾选背景图形。三栏视觉密度要配平——某一栏文字明显少时，补数据条（`.metrics`）或缩短邻栏。

## 三、可复制片段

**主动态（P1／P5）**

```html
<article class="story issued">
  <div class="story-top">
    <span class="no">01</span>
    <span class="col">国家标准</span>
    <span class="sig">9 月 1 日实施</span>
  </div>
  <h2>数据资产分类与登记两项国家标准正式实施</h2>
  <p><span class="ld">7 月 2 日，市场监管总局、国家标准委发布</span>……</p>
  <div class="scope"><b>适用对象</b>银行间债券市场参与者</div>
  <div class="src"><a href="…">机构｜文件简称</a> · 2026-07-02</div>
</article>
```

**编者按**

```html
<div class="editorial"><div class="eh">编者按</div><p>……</p></div>
```

**小卡（P5）**

```html
<div class="mini">
  <div class="tag">专家观点</div>
  <h3>一句话结论式标题</h3>
  <p>80 字以内，含姓名、机构、场合与主张。</p>
  <div class="src"><a href="…">机构｜标题</a></div>
</div>
```

**专题卡片（P3／P4）**

```html
<section class="poster-card">
  <h2>卡片标题</h2>
  <p>正文；或 <ul><li>要点</li></ul>；或 <table>…</table></p>
</section>
```

**流程条**：`<ol class="flow"><li>…</li>×4</ol>`，风琴折 6 步用 `.flow6`。

## 四、三种成品的差异清单

| 项 | 无编者按 | 有编者按 | 风琴折 |
|---|---|---|---|
| 页数 | 5 | 5 | 2 张 / 6 面板 |
| 编者按 | 无 | 5 处 | 每栏 1 条（4 条） |
| 封面目录 | 无（P1 直接进栏目） | 同 | 有（面板 01） |
| 时间节点页 | 无（并入来源行） | 同 | 有（面板 05） |
| 封底 | 无 | 同 | 有（面板 06） |
| 标题字号 | h1 27px / h2 20px | 同 | h1 21px / h2 13px |
| 正文字号 | 13.5px | 同 | 10.5px |

**内容必须一致**：三种成品的条目、标题、日期、来源行指向同一批事实。差异只在编者按有无、篇幅与版式，不允许风琴折里出现 A4 版没有的新条目。

## 五、生成与校验

```sh
# 1) 从母版填充后加工
sh scripts/finalize-html.sh 填充稿.html 成品-无编者按.html plain
sh scripts/finalize-html.sh 填充稿.html 成品-有编者按.html editorial

# 2) 结构自检
sh scripts/check-html.sh 成品-无编者按.html a4
sh scripts/check-html.sh 成品-有编者按.html a4
sh scripts/check-html.sh 成品-风琴折.html accordion
```

自检通过后仍需导出 PDF 核对：A4 五页版应为 5 页；风琴折应为 2 页横向 A4（842×595pt）。浏览器打印时若出现第 6 页空白，多为 `.page` 高度超出 296.8mm 或标签未闭合。
