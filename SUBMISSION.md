# 交付说明

## 0. 交付信息

| 项 | 值 |
|---|---|
| Fork | https://github.com/Dylanqxh/AI-Engineer-Quiz |
| 分支 | `feature/composite-filter-export` |
| 最终 commit SHA | 该分支远端 HEAD：`git rev-parse origin/feature/composite-filter-export` |

本文件随分支最后一个 commit 一起提交，一个 commit 无法写进自己的哈希，所以最终 SHA 以远端分支 HEAD 为准（推送后即固定）。拉取方式：

```bash
git clone git@github.com:Dylanqxh/AI-Engineer-Quiz.git
cd AI-Engineer-Quiz && git checkout feature/composite-filter-export
```

---

Keepstack（FastAPI + SQLite/FTS5 + 原生 JS）在原有 DAM 之上补齐"检索 → 分页浏览 → 导出清单"这条链路。
范围与验收口径见 [docs/quiz/SPEC.md](docs/quiz/SPEC.md)，任务拆分见 [docs/quiz/TICKETS.md](docs/quiz/TICKETS.md)，取舍过程见 [docs/quiz/DECISIONS.md](docs/quiz/DECISIONS.md)。

T01–T11 全部完成。README、ARCHITECTURE、ROADMAP、CHANGELOG、`seed.py` 与上游文档未改动。

---

## 1. 运行与验证步骤

```bash
uv venv --python 3.12
uv pip install -e '.[dev]'                      # dev extra = pytest + httpx

export KEEPSTACK_AI_ENABLED=false               # 不需要模型；离线确定性运行
export KEEPSTACK_OCR_ENABLED=false

# 场景数据（幂等，可重复执行；不依赖 seed 是否跑过）
KEEPSTACK_DATA_DIR=data-demo uv run --no-sync python -m keepstack demo

# 启动（http://localhost:8000，admin/admin）
KEEPSTACK_DATA_DIR=data-demo uv run --no-sync python -m keepstack
```

用独立数据目录（`data-demo/`）是为了让"demo 造出来的 39 条 active 素材"成为可复现的分母；`data/` 下若执行过 `seed`，总数会不同，但不影响任何断言。

自动化测试：

```bash
uv run --no-sync python -m pytest -q            # 本地（含 httpx）
python -m pytest -q                             # 模拟 CI（仅 requirements + pytest）
```

手工验收（题面 6 步）：

1. 跑 `demo` 并启动，用 `admin/admin` 登录。
2. 侧栏集合选 `Harbor Programme`，搜索框输入 `harbor`，标签行点 `+approved`、`+campaign`、`−internal`。
3. 排序切 `Oldest`，确认第一页内容随之变化；在无筛选状态下逐页翻完 4 页再翻回。
4. 点 `Export CSV`，用 Excel 打开中文正常，行数与页面总数一致。
5. 打开任意素材改标题 → 返回列表 → 列表与新导出的文件都反映修改。
6. 断网（或让 `/api/assets/export` 失败）后点导出 → 出现 `Export failed` 提示，页面不跳转、不白屏。

后端部分也可直接 curl 复核：

```bash
curl -s -X POST localhost:8000/api/auth/login -H 'Content-Type: application/json' \
     -d '{"username":"admin","password":"admin"}'
# 带 Bearer 逐个试：
# /api/assets?q=harbor&collection_id=<id>&include_tag=approved&include_tag=campaign&exclude_tag=internal&limit=12&offset=0
# /api/assets/export?q=harbor&collection_id=<id>&include_tag=approved&include_tag=campaign&exclude_tag=internal
```

---

## 2. 实测结果

数据基线（`python -m keepstack demo`，本机 Windows / Python 3.12.15）：

```
Demo catalogue ready: 40 assets (39 active), 2 collections, 5 tags (40 created, 0 already present).
Scenario: collection 'Harbor Programme' + harbor + approved + campaign - internal -> 12 assets, 4 pages at 12 per page.
```

第二次执行：

```
Demo catalogue ready: 40 assets (39 active), 2 collections, 5 tags (0 created, 40 already present).
```

即素材数、集合数、标签数均不变（幂等）。

| 项目 | 实测 | 断言位置 |
|---|---|---|
| 素材总量 / active | 40 / 39 | `test_demo_is_idempotent` |
| 每页 12 时的页数 | 4 页（12/12/12/3） | `test_demo_is_idempotent`、浏览器验收 |
| 同秒 `created_at` | 4 条（`2026-02-18T08:50:00+00:00`），跨第 1/2 页边界 | `test_demo_contains_the_boundary_rows` |
| 题面场景（集合 + harbor + approved + campaign − internal） | **12** | `test_demo_scenario_query_is_predictable` |
| 去掉集合条件 | 13（多出"标签对、集合错"的一条） | 同上 |
| 去掉排除条件 | 15（多出 3 条带 `internal` 的） | 同上 |
| 仅 `q=harbor`（全库） | 32（含 1 条无标签、1 条集合外） | 手工核对 |
| 逐页合并 == 不分页 | 39 条、无重复无遗漏 | 浏览器验收、`test_filters.py` 同类用例 |
| 导出行数 | 13 条记录 = 1 表头 + 12 数据行 | 浏览器验收、`test_api.py` |
| 导出与列表顺序 | 逐条一致（`sort=oldest` 下核对） | 同上 |

自动化测试：

| 环境 | 结果 |
|---|---|
| `uv run --no-sync python -m pytest -q`（含 httpx） | **68 passed, 2 skipped**（skip：本地无 CLIP 模型、无 tesseract） |
| 新建 venv + `pip install -r requirements.txt pytest`（无 httpx，等价 CI） | **65 passed, 5 skipped**（多 skip 的 3 条是 `importorskip("httpx")` 的 L3 用例） |

题面点名的 5 类测试覆盖位置：

| 类别 | 用例 |
|---|---|
| 组合筛选 | `tests/test_filters.py` |
| 多页结果 | `tests/test_filters.py`（分页合并 == 不分页） |
| 相同创建时间 | `test_same_second_rows_stitch_across_pages` |
| 导出一致性 | `tests/test_api.py` |
| 修改后的查询结果 | `tests/test_consistency.py`（改标题/描述、加标签、删标签后，查询与导出同步） |

手工验收 6 步全部通过。本机用 Chromium 驱动一次性脚本执行（脚本不入库，见 §4）：

```
step 0 — login                        : 12 卡 / Page 1 / 4 / 39 assets
step 1-2 — 四条件组合                  : 5 个 chip 齐全，total=12，单页
step 3 — Oldest + 逐页                  : 4 页 39 条唯一，末页 Next 禁用
step 4 — 导出                          : keepstack-export-<时间戳>.csv，BOM 在，12 行，
                                         顺序==列表，逗号/引号/换行/中文 round-trip，tags=approved|campaign|港口
step 5 — 改标题                        : 列表与新导出均出现新标题（随后改回，保持数据可复现）
step 6 — 导出失败                       : toast「Export failed」，仍停留在列表页
empty state                            : 0 结果时只有「No assets match these conditions.」，分页区隐藏
```

---

## 3. 主要取舍

**查询层：一个构造入口，而不是三层拼接。** `build_query()` 在同一块里追加 SQL 片段与参数，`from/where/params/order` 一次产出；`COUNT(*)`、分页 `SELECT`、导出共用同一份 `where/params`。"导出一致"因此是结构性质，而不是两处代码互相约定。标签/集合用 `EXISTS`/`NOT EXISTS`，避免 JOIN 放大行数、让 `total` 失真。

**关键词保留 `JOIN asset_fts`。** 曾按"全部改子查询"实现，实测 2 万条库上 `q=harbor` 从 0.2 ms 退化到约 2451 ms（宽泛关键词约 6000 倍），因为驱动表从 FTS 变成 `assets`。结论保留 JOIN，`MATCH` 谓词与参数仍同块追加——错位的根因是片段与参数分离，不是 JOIN 本身。

**排序彻底放弃 bm25。** 题面要求"有关键词时也遵守所选排序"，且每种排序追加 `a.id` 同向 tie-break，`oldest == newest` 的反转与跨页无重复才可断言。

**分页上限不动。** `limit>200` 仍走 `Query(le=200)` 的 422（既有 API 契约），只夹紧下限（`limit<1`→1、`offset<0`→0）。

**导出复用而非复制。** 流式生成器 + `csv.writer`，BOM 与表头同块输出；多标签 `|` 连接并按名称排序（同一素材多次导出字节一致）；零结果仍出表头；审计失败只降级、不影响下载。路由声明在 `/api/assets/{uuid}` 之前。

**前端零构建、零新依赖。** 多标签用重复查询参数（标签名可能含逗号）；`api()` 统一持有 AbortController（key=`library`），新请求 abort 旧请求，`AbortError` 静默；失败只提示、不清空已有结果。

**导出跟的是"页面上正在显示的那一页"。** 导出快照取自最近一次**成功渲染**的条件（`renderedConditions`），而不是 `state` 的最新值。正常情况下两者相同；只有当最近一次请求失败时它们会分叉——此时页面（结果、chips、总数）仍停留在旧条件，导出也必须停在同一处，否则文件行数会与页面显示的总数对不上。失败提示因此写明"The list still shows your previous conditions."

**标签 UI 的互斥选择。** 同一标签既"必须包含"又"必须排除"必然为 0 条，所以侧栏 `+`/`−` **与手动输入框**共用同一套逻辑：加入一侧时从另一侧移除，而不是叠加出空结果。接口层仍严格按规格返回 `total=0`（有测试钉住）。

**标签输入框在词表不可用时禁用。** 输入框用 `/api/tags` 的完整词表校验（facets 只有 top 25）。该请求失败时输入框禁用并说明原因，而不是对真实存在的标签误报"不存在"；之后任意一次成功的列表请求会重试，成功即恢复。

**demo 独立于 seed。** `seed.py` 是一条通用漂亮的样例库，题面场景需要刻意构造边界（同秒跨页、inactive、标签矛盾、含逗号/引号/换行的字段、中文标签），塞进 seed 会污染它；`demo` 自建 admin 与集合、以 filename 判重、`created_at` 用确定性常量入库后回写。

**顺手修掉一个既有前端缺陷（超出 6 修清单，已记录）。** `api()` 把 JSON 放进 body 却没设 method，浏览器按规范拒绝"GET + body"，导致登录直接失败（`Invalid credentials`）。改为 JSON 请求默认 POST。这条只有在真实浏览器里才会暴露——jsdom 桩 fetch 不会报错，是本轮验收唯一新增的必要改动。

---

## 4. 限制与未完成项

- **前端没有自动化测试**（T08–T10 的规定如此，项目零构建、无测试框架）。本轮的验证方式是两份一次性脚本：jsdom 驱动的逻辑检查、Chromium（playwright-core）驱动的 6 步验收。二者都只在本机运行、不入库，因此 PR 的 CI 不覆盖前端。
- **导出在浏览器端整份缓冲**：后端是 chunked 流式输出，但前端用 `await res.blob()` 一次读完再触发下载，大导出时内存峰值等于整份 CSV 的体积（无进度条、无断点续传）。
- `status` 参数仍可由客户端指定（既有契约），导出端点则强制 `active`。
- 语义搜索入口已从 UI 移除，后端保留但不适配筛选条件。
- 导出无进度条、无断点续传、不落盘；不做跨请求快照。
- 本轮（T07–T11 与附带修复，共 12 个 commit）已推送至 `origin/feature/composite-filter-export`；T01–T06 此前已在该分支上。`origin/main` 未合并（按题面由需求方决定）。核对命令：`git rev-list --count origin/feature/composite-filter-export..HEAD`（应为 0）。
- 第 2 轮定下的 7–11 项未修，见 §6。

---

## 5. 多标签 CSV 格式

导出的 `tags` 列是**一个单元格内的多个标签名**，用 `|` 连接，并按名称升序：

```csv
uuid,title,description,filename,media_type,tags,created_at
...,"Harbor berth 07, ""north pier""\nnight shift","港湾 7 号泊位, ""north pier"" 夜班复核\n第二行：缆绳与护舷",harbor-berth-07.jpg,image,approved|campaign|港口,2026-02-18T08:54:00+00:00
```

- 分隔符选 `|` 而不是 `,`：逗号是 CSV 分隔符；分号对中文 Excel 没有额外好处。
- 排序保证同一素材多次导出的字节一致，便于 diff。
- 文件为 UTF-8 **带 BOM**（`utf-8-sig`），这样双击用 Excel 打开中文不乱码。
- 标签名本身若含 `|`，会被误读成两个标签。当前写入路径不禁止这种名字，属已知边界（§6 第 6 条）；需要时改分隔符或改用引号包裹的 JSON 数组。
- 字段内的逗号/引号/换行全部交给 `csv` 模块（RFC4180：含分隔符的字段加引号，字段内引号双写），已用 `csv.reader` round-trip 断言。

**对 pandas 的影响**：`pandas.read_csv(path)` 默认把 BOM 当成内容，第一列名会是 `\ufeffuuid`，按 `df["uuid"]` 取值会 `KeyError`。两种规避：

```python
df = pd.read_csv(path, encoding="utf-8-sig")        # 推荐
df.columns = [c.lstrip("\ufeff") for c in df.columns]
```

读完后 `tags` 需要再拆一次：`df["tags"].fillna("").str.split("|")`（空标签会得到 `[""]`，需要时先过滤）。

---

## 6. 已知问题清单（第 2 轮的 7–11 项）

1. **删标签不重建 embedding**：`DELETE /api/assets/{uuid}/tags/{name}` 只调 `reindex_fts`，向量里仍保留旧标签文本，语义检索会命中已删标签。修法是补一次 `reindex_embedding`，但会改变"删标签"的耗时特征，本轮按题面只记录。
2. **facets 不随筛选联动**：侧栏的媒体类型与 `Top tags` 是全库聚合（且标签只取 top 25），不反映当前筛选。侧栏标题保持 `Top tags`，没有改写成"Matching"，避免把全库数字误读为当前匹配数；当前匹配数只出现在分页区。
3. **`status` 可任意指定**：`GET /api/assets` 接受 `status` 参数，客户端可以查 `inactive`/`deleted` 素材。导出端点不声明该参数并强制 `active`。收紧会改变既有契约，未做。
4. **语义搜索忽略筛选**：`mode=semantic` 只吃 `q` 与 `media_type`，集合与标签条件被丢弃。题面允许隐藏入口，故入口已从 UI 移除、后端保留。
5. **`_fts_query` 的拆词行为**：只保留字母数字，其余字符变空格，每个词加 `*` 前缀匹配。`harbor's` 变成 `harbor` + `s*`，可能命中含 "s..." 的词；中文按 `unicode61` 分词，不是子串匹配。题面要求"沿用现有分词"，未改造。

本轮实现中另外记录的边界（非缺陷，均为有意选择）：

6. 标签名含 `|` 会破坏导出的 `tags` 列解析（§5）。
7. `demo` 每次运行都会把 `created_at`/`description`/`status` 回写成计划里的值——这是幂等与可复现的代价：手动改过 demo 素材的元数据后，再跑 `demo` 会被覆盖。
8. 列表页第 2 页之后的空页不可达：结果集缩小（改标签、删素材）时会自动落到最后一页，而不是停在越界页。
9. 前端导出文件名取自服务端 `Content-Disposition`；服务端不可达时提示"Export failed"，不重试。
10. 浏览器验收脚本未入库，因此上述前端行为没有 CI 看护。
11. 列表请求失败时，页面（结果、chips、总数）与导出都停在**上一组成功条件**上，不会自动重试；用户再改任一条件即重新查询。
12. 手动标签输入框在 `/api/tags` 不可用期间禁用，只能用侧栏 `+`/`−`（它们只覆盖 facets 的 top 25）；词表恢复后自动解禁。
