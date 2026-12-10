# 需求分析与决策记录

本文件记录本题在动手实现之前的需求澄清过程：问了什么、为什么那样推荐、最终怎么定。
目的是让评审能顺着决策链理解取舍，而不是只看结果。

- 提问方式：按决策树逐轮推进，每轮只问前置条件已明确的问题；事实由实现者自查（读代码、读配置、跑验证），决策由需求方拍板。
- 结论摘要见 [SPEC.md](SPEC.md) §附。

---

## 1. 事实核查（提问前已完成，不是猜测）

读过的材料：`README.md`（题面）、`ARCHITECTURE.md`、`keepstack/` 全部 17 个模块、
`web/`（`index.html` / `app.js` / `styles.css`）、`tests/test_core.py`、`pyproject.toml`、
`requirements.txt`、`.github/workflows/ci.yml`、git 历史。

关键事实：

| 事实 | 依据 |
|---|---|
| 仓库干净，`main` 与 `origin/main` 同步于 `3aa137c`（收到题目的版本），作业分支尚未创建 | `git log` / `git status` |
| 无 `data/`、无 `.venv`；本机 Python 3.13.14 + uv 0.13.5，fastapi/Pillow/pytest 均未安装 | `python -c "import fastapi"` |
| `search.py` 只有单值 `tag` 参数，无包含/排除多标签入口 | `search.py:62-65` |
| `q` 非空时 `order` 被 `bm25(asset_fts)` 覆盖，`sort` 失效 | `search.py:71` |
| `ORDER BY created_at` 无 tie-break | `search.py:20-24, 79` |
| `_card()` 不含 `description` / `tags` | `search.py:155-170` |
| 全仓库无任何 CSV 导出代码 | `grep -ri csv` 仅命中 `metadata.py` 的扩展名白名单 |
| 前端 `state` 全为单值，`loadLibrary()` 写死 `limit=120`，无分页/导出入口/竞态保护 | `web/app.js:4-5, 66-77` |
| `_facets()` 返回全库统计，只取 top 25 标签 | `search.py:136-152` |
| seed 生成 24 条素材 + 3 个集合，**无 harbor 素材、无 approved/campaign/internal 标签** | `seed.py:27-40, 88-101` |
| CI 在 Python 3.10/3.12 上跑，只安装 `requirements.txt + pytest`，**没有 httpx** | `.github/workflows/ci.yml:13, 23` |
| 现有测试只有 pipeline 层，无 API 级测试 | `tests/test_core.py` |

### 1.1 实测出的缺陷（不是读出来的，是跑出来的）

**缺陷 A：组合筛选的参数绑定错位（严重）**

`search()` 把 `join` 拼在 `WHERE` 之前，但 `params` 按 `[status, q, media, tag, collection]` 顺序传入。
最终 SQL 的占位符顺序却是 `tag → collection → status → q → media`。复刻该拼装后：

```
SQL   : SELECT a.id FROM assets a JOIN asset_fts f ON ... JOIN asset_tags at ... t.name = ?
        WHERE a.status = ? AND asset_fts MATCH ?
params: ['active', '"harbor"*', 'approved']
rows  : []        # 期望 [1]
```

即 `t.name` 被绑成 `'active'`、`status` 被绑成 `"harbor"*`、`MATCH` 拿到 `"approved"`。
**题面的核心场景（关键词 + 集合 + 多标签）在现有代码上跑不出正确结果。**

**影响范围比"组合条件"更广（2026-12-10 补测）**：只要 `tag` 或 `collection_id` 出现在参数里，
占位符就会整体前移，**单独使用同样失效**。实测：

```
search(tag="approved")          -> total=0   # 期望 1
search(collection_id=<id>)      -> total=0   # 期望 1
search(q="harbor")              -> total=1   # 正确
search(q="harbor", tag="approved") -> total=0
```

因此 T02 的验收前提已修订：带标签/集合的查询是"从错变对"，而不是"与改前一致"（见 §5）。

**缺陷 B：纯符号关键词导致 500**

`_fts_query("!!!")` 过滤后返回空串，`asset_fts MATCH ''` 抛
`OperationalError: fts5: syntax error near ""`。题面点名要"合理处理特殊字符输入"。

**缺陷 C：非法分页参数静默失效**

`OFFSET -5` 被 SQLite 当作 0，返回第一页且状态码 200，既不报错也不纠正。

---

## 2. 决策树与逐轮决策

### 第 1 轮：根节点（目标、档位、技术栈边界）

| # | 问题 | 推荐 | 最终决定 | 理由要点 |
|---|---|---|---|---|
| Q1 | 本次目标是按 README 交这道题，还是用这套代码做别的事？ | 按 README 交付 | **按 README 交付** | 题面已写死范围、验收口径、交付物与评审维度；偏离会让后续取舍失去参照 |
| Q2 | 投入档位：A 最小可用 / B 稳健工程 / C 超出题面？ | B | **B** | 题面点名要求稳定排序、非法参数、特殊字符、导出一致性，A 档会直接丢分；C 档会挤掉测试与文档，而评审权重在完成度与正确性 |
| Q3 | 是否允许新增运行时依赖、前端构建、改 schema？ | 全部否，仅可加索引 | **零新增依赖、零构建、schema 不改（仅加索引）** | `ARCHITECTURE.md` 与 ADR-0001/0003 把"四依赖、零构建、单文件"写成项目身份；CSV 用标准库足够 |

### 第 2 轮：数据与范围边界

| # | 问题 | 推荐 | 最终决定 | 理由要点 |
|---|---|---|---|---|
| Q4 | 场景数据放哪：扩 seed / 独立幂等脚本 / 仅测试 fixture / 只写步骤？ | 独立幂等脚本 | **独立脚本 `python -m keepstack demo`，`seed.py` 不动** | 题面场景需刻意构造（同秒时间戳、跨页、含逗号引号换行的字段），不该污染通用 demo seed；且 `ingest_stream` 只能写"当前时间"，同秒数据必须在入库后 `UPDATE`，这类逻辑不适合塞进上游文件 |
| Q5 | 语义搜索入口怎么处理？ | 从 UI 隐藏，后端保留 | **同推荐** | 题面允许隐藏；若保留入口，评审切过去会发现筛选条件被静默丢弃，比"没有入口"更像没做完 |
| Q6 | "影响本题必须修"的边界划在哪？ | 6 修 / 5 记录 | **同推荐，7–11 只记录** | 题面把"范围外记录即可"写成明确条款，评审看的是判断边界的能力；收紧 `status` 会改变既有契约、改分词会违背"沿用现有分词" |

**6 修**：参数绑定错位、`MATCH ""` 500、bm25 覆盖排序、无 tie-break、负 offset、`_card` 缺字段。
**5 记录**：删标签不重建 embedding、facets 不联动、`status` 可任意指定、语义搜索忽略筛选、`_fts_query` 拆词行为。

### 第 3 轮：查询契约

| # | 问题 | 推荐 | 最终决定 | 理由要点 |
|---|---|---|---|---|
| Q7 | 标签参数形态：重复参数 / 逗号分隔 / JSON / POST body？ | 重复参数 + `tag` 兼容别名 | **同推荐** | 标签名可能含逗号；`URLSearchParams.append` 天然对应；导出端点可原样复用同一组参数，"一致性"成为结构性保证 |
| Q8 | "必须包含全部标签"的 SQL：EXISTS / JOIN+GROUP BY / IN 子查询？ | EXISTS | **同推荐** | JOIN 会让 `COUNT(*)` 膨胀、`total` 失真；EXISTS 逐条叠加，天然支持任意包含+排除组合且不产生重复行 |
| Q9 | 关键词下是否放弃 bm25？tie-break 用什么？既有 `name`/`largest` 留不留？ | 放弃 bm25；`id` 同向 tie-break；保留 | **同推荐** | 题面写死"有关键词时也遵守所选排序"；`id` 唯一单调且能让 ASC/DESC 互为镜像，便于断言"无重复无遗漏" |
| Q10 | API 用 `limit/offset` 还是 `page/page_size`？越界报错还是夹紧？超界返回空页还是跳末页？ | 保留 `limit/offset`；夹紧返 200；返回空页 | **同推荐，但上限例外**：`limit<1`、`offset<0` 夹紧；`limit>200` 保留既有 422（见 §5 修订记录） | 改参数名破坏既有契约；越界属可恢复输入，报错会让 UI 多一套分支；返回空页保证"页码/总数/结果"三者自洽。上限沿用原有报错行为，避免改变既有 API 契约 |

### 第 4 轮：导出契约

| # | 问题 | 推荐 | 最终决定 | 理由要点 |
|---|---|---|---|---|
| Q11 | 导出端点形态：独立 GET / 同端点 `?format=csv` / POST？ | 独立 `GET /api/assets/export`，声明在 `{uuid}` 之前 | **同推荐** | Starlette 按注册顺序匹配，`/api/assets/{uuid}` 已在前，否则 `uuid="export"` 会 404；独立端点可独立测试、可 curl |
| Q12 | 浏览器如何带 Bearer token 下载？ | `fetch` + `Blob` + `<a download>` | **同推荐** | 唯一既不动鉴权体系又能拿到状态码、从而"提示下载失败"的方案；token 放查询串会把凭证写进日志与历史 |
| Q13 | 多标签分隔符与编码？ | `\|` 连接；UTF-8 带 BOM | **同推荐** | 逗号会与 CSV 分隔符冲突；分号在中文 Excel 无额外收益；BOM 是为了评审双击用 Excel 打开中文不乱码 |
| Q14 | 字段顺序/时间格式/流式/零结果/审计/文件名 | 按题面顺序；ISO 原样；流式；出表头；写 `asset.export`；ASCII 文件名 | **同推荐** | 时间原样才能与列表逐字符比对；流式零成本且让"不受 limit 限制"在代码上一目了然；导出属数据外流，不记审计反而显得没读代码 |

### 第 5 轮：前端与交付

| # | 问题 | 推荐 | 最终决定 | 理由要点 |
|---|---|---|---|---|
| Q15 | 筛选区形态 / 清除语义 / 每页条数 | 侧栏 `+`/`−` + 手动输入补漏；单个 Clear all + 每项 `×`；12 条 | **同推荐** | facet 只返回 top 25，必须有输入框兜底；两个清除按钮会产生"清了一半"的困惑；12 条让 seed 的 24 条正好 2 页 |
| Q16 | 竞态：AbortController / 请求序号 / 两者 | AbortController，统一封装；导出用条件快照 | **同推荐** | 能真正取消在途请求；`AbortError` 只需在 `api()` 里识别一次；导出用快照才不会自己破坏"导出与列表一致" |
| Q17 | 分支名与 commit 粒度 | `feature/composite-filter-export`；约 7 个语义 commit，测试先行 | **同推荐，粒度改为 1 ticket = 1 commit（共 11 个）** | 题面"Review 结合提交历史讨论关键决策"，历史本身是评分材料；按 ticket 切分后每个 commit 恰好对应一个可验证的行为变化 |
| Q18 | SUBMISSION.md 范围 / 是否改 README | 四段 + 多标签格式 + 已知问题；README 一字不改 | **同推荐** | README 是考卷；新增信息全收进 SUBMISSION.md，评审阅读路径最短 |

---

## 3. 决策树形状（摘要）

```
目标：按 README 交题 · 档位 B · 零新增依赖
├── 数据：独立幂等 demo 脚本（seed 不动）
├── 边界：6 修 / 5 记录
├── 查询：include_tag/exclude_tag 重复参数 → EXISTS 子查询 → 放弃 bm25 + id tie-break → limit/offset 夹紧
├── 导出：GET /api/assets/export（先于 {uuid} 注册）→ 共用 build_query → 流式 + BOM + `|` 连接
├── 交互：侧栏 +/− + 输入框 → chips + Clear all → 每页 12 → AbortController
└── 交付：feature/composite-filter-export · 1 ticket = 1 commit（11 个） · SUBMISSION.md · 不动 README
```

---

## 4. 尚未拍板的实现细节

无。原 SPEC §8 的 4 项默认取值，连同拆分 ticket 时新增的 6 项，均已在 2026-12-10 确认，见 [SPEC.md](SPEC.md) §8 与 [TICKETS.md](TICKETS.md) 末尾。

---

## 5. 过程偏差记录

- 原计划"docs 提交放在最后"，实际改为**先落文档再实现**：需求与决策在动手前成形，历史顺序与真实思考顺序一致，也更便于评审先读结论再看代码。
- **2026-12-10 修订（Q10 分页越界）**：原决定"`limit>200` 夹到 200 返 200"。拆分 ticket 时发现这与 `app.py` 现有的 `Query(60, le=200)` 冲突（该约束会先返回 422），属于"改变既有 API 报错行为"。经确认改为：**只夹紧下限（`limit<1`、`offset<0`），上限保留 422**。影响 SPEC §3-F2、§4.1、§4.5、§5.3、附录，以及 TICKETS T03。
- **2026-12-10 修订（Q17 提交粒度）**：由"约 7 个语义 commit"改为"1 ticket = 1 commit，共 11 个"，使每个 commit 对应一个可独立验证的行为变化。
- **2026-12-10 修订（T02 验收前提）**：原文写"单标签、单集合、单关键词、无条件的查询结果与改前逐条一致"，前提不成立——实测单标签与单集合当前就返回 0 行（见 §1.1 补测）。T02 的验收改为：带标签/集合的五种查询形态从 0 行变为正确结果；只要求纯关键词与无条件查询不回归。
- **2026-12-10 T01 实现记录（夹具作用域）**：按 TICKETS T01 要求，`init_db`、`admin_user`、`make_asset`、`make_collection` 均为 session 级。为避免 session 级工厂把数据泄漏给后续用例（T03 跨页合并、T06 导出行数都依赖精确的 `total`），另加一个 autouse 的 function 级清理夹具：记录每个用例新建的素材/集合，用例结束即删除（先删 `asset_fts` 与 `assets`，再删集合）。session 级保证建库与用户只做一次，清理夹具保证用例之间互不影响。

  这条清理设计有一个必须写明的约束：**不要从 session 级夹具里调用 `make_asset` / `make_collection`**。工厂产出的行由 function 级夹具记账，在 session setup 阶段造的数据会被算在"第一个恰好运行的用例"名下，并在该用例结束时删掉，后续用例复用 session 夹具时会拿到已不存在的行。需要跨用例的边界数据（T03 同秒素材、T07 demo 场景）必须在用例内部现造。该约束已写进 `tests/conftest.py` 的模块 docstring。

  另外，临时数据目录由 session 收尾的 `_reclaim_data_dir` 在 `shutil.rmtree` 中回收（先关闭主线程连接，否则 Windows 上删除打开中的 `keepstack.db` 会失败）。不加这一步，每次 `pytest` 都会在系统临时目录留下一个约 300 KB 的 `keepstack-test-*` 树。

- **2026-12-10 修订（T02 关键词不再改子查询）**：T02 原任务写"关键词、媒体类型、单标签、集合筛选全部改为 `EXISTS` 子查询"。实现时按此做过一版，代码审查发现**关键词路径性能回退**：去掉 `JOIN asset_fts` 后 `bm25()` 只能在相关子查询里取回，驱动表从 FTS 变成 `assets`，每个资产要跑两次 `MATCH`。同库同查询、2 万条资产实测：`q=harbor`（20 条命中）0.2 ms → 2451 ms，宽泛关键词（19980 条命中）39 ms → 56 s，约 6000 倍。

  结论：**关键词保留 `JOIN asset_fts`**，`MATCH` 谓词与参数仍与片段同块追加（错位问题的根因是 JOIN 片段与参数列表分离，不是 JOIN 本身）；标签、集合、媒体类型仍为 `EXISTS`。代价是 `QuerySpec` 多一个 `from` 字段，收益是 `COUNT(*)` 与分页共用同一份 `from/where/params`、单进程内只有一份 `params`（T06 导出直接复用，绑定顺序不含额外的 rank 参数）。修复后同机实测回到 0.08 ms（COUNT）/ 0.21 ms（分页）；`search()` 余下的约 10 ms 是 `_facets` 的全库聚合，属既有行为、不在本 ticket 范围。

- **2026-12-10 T02 实现记录（索引当前无人使用）**：TICKETS/SPEC 要求追加 `asset_tags(tag_id, asset_id)` 索引。`EXPLAIN QUERY PLAN` 实测：单标签过滤与 `_facets` 都是**以 asset_id 关联**，走主键 `(asset_id, tag_id)` 的自动索引，`idx_asset_tags_tag` 不会被选中。

  两个收口方向：把标签过滤改成"从 tag 出发"（`a.id IN (SELECT asset_id FROM asset_tags WHERE tag_id = ...)`），或保留索引但写明用途。选后者，因为 SPEC 附录已锁定"每个标签一个 `EXISTS`/`NOT EXISTS`"，改成 `IN` 会同时推翻那条决定并让 T04 的排除条件另做一套；而 `(tag_id, asset_id)` 正是"素材带哪些标签"反向查询（多标签、按标签聚合 facet）需要的方向。索引保留、注释据实改写，本 ticket 不为它引入查询改动。

- **2026-12-10 T02 实现记录（T03 的 500 被按住）**：`q="!!!"` 净化后为空串仍绑 `MATCH ''` → `OperationalError`，与改前一致。修复属 T03（"净化后为空视为无关键词"），本 ticket 刻意保留并在 `search.py` 注释、`test_filters.py` 的 `xfail(strict=True)` 用例里各留一处，T03 修好后该用例会以 XPASS 失败，提醒把它改成正式断言。

- **2026-12-10 T03 实现记录（422 用例落在 L3）**：TICKETS T03 写"全部通过公开函数 `search()` 断言"，但 `limit=9999` / `limit=abc` 的 422 由 `app.py` 的 `Query(le=200)` 在框架校验阶段产生，`search()` 里没有这条上限（直接调用路由函数也拿不到校验结果）。按 SPEC §5.2 的分层，排序、跨页、下限夹紧、`q=!!!` 用 L1（`search()`）断言；两条 422 与 `offset=-1` 的 200 用 `pytest.importorskip("httpx")` + `TestClient`（L3）放在 `test_filters.py` 末尾。CI 无 httpx 时该用例 skip（模拟 CI 安装集实测 38 passed / 3 skipped，本地 39 passed / 2 skipped）。

- **2026-12-10 T03 实现记录（bm25 用例改为排序用例）**：T02 的 `test_keyword_ranking_stays_relevance_ordered` 钉的是"关键词按 bm25 排"，与本 ticket"有关键词时也遵守所选排序"直接冲突，已替换为 `test_keyword_obeys_requested_sort_not_relevance`：三条素材的关键词重复次数与创建顺序相反，bm25 会给最旧的一条排第一，所选 `newest` 会给最新的一条排第一，因此该用例只在 ORDER BY 里确实是所选排序时通过；同一用例顺带断言 `oldest == newest` 反转与未知 `sort` 回退。

- **2026-12-10 T03 实现记录（夹紧位置与性能）**：`limit/offset` 的夹紧放在 `search()` 入口，语义模式分支也一并覆盖（其分页是 Python 切片，负 offset 会从尾部取值）；本 ticket 不验收语义模式，此处只是共用一处夹紧。查询计划复核：关键词路径仍以 FTS 为驱动（`SCAN asset_fts` → `SEARCH a USING INTEGER PRIMARY KEY` → `TEMP B-TREE FOR ORDER BY`），2 万条实测 `q=harbor`（20 命中）8–10 ms、宽泛关键词（20000 命中）37–39 ms，其中约 7 ms 是 `_facets` 的全库聚合（既有行为、不在本 ticket 范围），与 T02 记录同量级，去掉 bm25 未带来回退。

- **2026-12-10 T03 复审修复（L3 用例泄漏临时目录）**：新增的 `TestClient` 用例在 worker 线程里另开一条 thread-local SQLite 连接，session 结束时该连接仍持有主库文件，Windows 下删不掉；而 `_reclaim_data_dir` 用 `shutil.rmtree(..., ignore_errors=True)` 把失败完全吞掉，于是每次运行静默多留一个 `keepstack-test-*`（实测：只跑该用例 35 → 36，连跑两次 36 → 37）。修复两点：① 用例 `try/finally` 里 `client.close()`；② 清理夹具关连接后 `gc.collect()`，再重试删除若干次，仍失败就 `warnings.warn` 出路径。修完连跑两次目录数不涨（36 → 36）。教训：**清理路径上的 `ignore_errors=True` 等于把回归藏起来**，后续加夹具时不要再复制这行。

- **2026-12-10 T03 复审修复（覆盖面两处）**：① `test_same_second_rows_stitch_across_pages` 的三条标题改为完全相同——原写法 `... 0/1/2` 互不相同，`ORDER BY a.title` 本身已能定序，`name` 那一支的 `a.id` tie-break 从未生效，等于四种排序里有一支是空断言；② 新增 `test_multi_condition_paging_matches_unpaged`：`status + MATCH + media_type + tag EXISTS + collection EXISTS` 五个占位符一起绑、再叠 `LIMIT/OFFSET`，5 条命中分 3 页（2/2/1）逐页合并 == 不分页，并配三条各失败一个条件的干扰行。这是历史缺陷最典型的形态（参数整体错位），此前只有"不分页"的用例守着。

- **2026-12-10 T04 实现记录（短路仍返回 facets）**：SPEC §4.1 写"`include ∩ exclude ≠ ∅` 时直接返回 `{total:0, items:[]}`，不查库"。实现时短路放在 `search()` 的关键词路径上、`build_query` 之前，但返回值仍带 `facets`（与正常搜索同一形状）。理由：`_facets()` 是全库聚合、从不反映筛选（SPEC §4.5 与 R15），省略该键会让前端 `renderFacets()` 拿到 `undefined`，"不查库"要免的是匹配查询，不是这个聚合。语义模式在短路之前返回，因此不受影响（其忽略筛选属已记录的已知问题）。

- **2026-12-10 T04 实现记录（归一化单点、别名两层可用）**：标签的 `strip().lower()`、去重、`tag` 并入 include 集合，统一由 `_tag_filters()` 一处完成，`build_query()` 与 `search()` 都调用它；`search()` 把归一化后的两份列表再传给 `build_query()`（重复调用是幂等的）。这样 `build_query()` 既接受原始参数（T06 导出会直接调它），也允许 `search()` 先用同一结果做交集判断，避免"短路判定一套归一化、SQL 又一套"。空白或纯空格的标签值在归一化阶段丢弃——否则会生成 `t.name = ''` 这种恒不命中的条件。（题面与 §4.5 都没点名这个输入，属实现自保，未单独立用例。）

- **2026-12-10 T04 实现记录（排除条件的查询计划）**：`NOT EXISTS` 与 `EXISTS` 同构，`EXPLAIN QUERY PLAN` 显示每个标签仍是 `SEARCH t USING COVERING INDEX sqlite_autoindex_tags_1 (name=?)` + `SEARCH at USING COVERING INDEX sqlite_autoindex_asset_tags_1 (asset_id=? AND tag_id=?)`，驱动表仍是 FTS（关键词路径）或 `assets`（纯筛选），与 T02 记录一致：`idx_asset_tags_tag` 依旧不被选中，多标签/排除没有引入新的整表扫描。题面场景实测（临时库 6 条素材）：`q=harbor + collection + approved,campaign − internal` 命中 1 条，`inactive` 与含 `internal` 的素材均被剔除，`params` 顺序为 `['active', '"harbor"*', 'approved', 'campaign', 'internal', <collection_id>]` 与 5 个 `EXISTS`/`NOT EXISTS` 占位符同序。

- **2026-12-10 T07 实现记录（demo 用子进程测，不碰共享测试库）**：`tests/test_demo.py` 不调用 `demo.run_demo()`，而是以 `python -m keepstack demo` 在独立 `KEEPSTACK_DATA_DIR` 里跑，断言直接读那个库的 SQLite 文件，查询断言另起一个子进程调 `search.search()`。原因有二：① demo 的素材不是 `make_asset` 造的，session 级清理夹具不认识它们，直接跑会污染共享测试库（T03 的跨页用例与 T06 的导出行数都依赖精确 total）；② 直接测命令本身，顺带覆盖"全新数据目录、未跑过 seed 也能起"。代价是 `test_demo.py` 约 12 秒（3 次 demo 运行），是可接受的取舍。

- **2026-12-10 T07 实现记录（created_at 回写与判重键）**：`ingest_stream` 只能写"当前时间"，同秒组与"跨页边界"必须入库后 `UPDATE`；判重键用固定 `filename`（计划里唯一），命中则回写 title/description/status/created_at 并补标签，未命中才入库。这样"改过的计划再跑一次"是更新而不是留下旧副本；代价是手动改过 demo 素材的元数据会被回写覆盖，已写进 SUBMISSION §6 第 7 条。

- **2026-12-10 T08–T10 实现记录（前端验证方式）**：三个 ticket 都写明"不新增自动化测试，提供手工步骤"，仓库也确实没有前端测试框架。为了不把"手点一遍"当作唯一证据，本轮另写了两份一次性脚本（不入库）：jsdom 加载真实 `index.html` + `app.js`、桩 fetch，跑筛选/分页/导出/失败/竞态的分支；再用 playwright-core 驱动本机 Chromium 走完 SPEC §5.4 的 6 步（登录、四条件、翻页、导出、改标题、导出失败）。二者都在最终状态与 T09 中间状态上跑过。结论：前端行为有本机证据，但没有 CI 看护（SUBMISSION §4 第 1 条）。

- **2026-12-10 T08 实现记录（既有缺陷 D：JSON 请求用了 GET）**：`api()` 原实现把 `json` 序列化进 `opts.body` 却没有设 `method`，浏览器按 Fetch 规范拒绝 `GET + body`，登录因此稳定失败并落到 `catch` 显示 "Invalid credentials"。这条不在第 2 轮的 6 修清单里，但 T08 重写请求层时正落在同一行，且不修就无法完成手工验收第 1 步。处理：`json` 请求默认 `method: "POST"`（调用方显式给 PATCH/DELETE 的不受影响），单独一个 `fix(web)` commit，不算进 11 个 ticket 的映射。附带教训：jsdom 桩 fetch 不校验 method/body，这类缺陷只有真实浏览器会报。
