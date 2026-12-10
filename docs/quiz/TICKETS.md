# 开发 Tickets

由 [SPEC.md](SPEC.md) 拆分而来。本文件不重复需求论证，只回答"按什么顺序、分几步、每步做到什么算完成"。

- 拆分单位：**一个可独立验证的行为变化**，而不是按文件或按层切。
- 粒度约束：每个 ticket 能在一个 AI Coding 会话内完成；测试与该 ticket 的实现同时交付。
- 提交约束：**1 ticket = 1 commit**，共 11 个（已确认，见 SPEC §8 第 10 项）。

---

## 拆分思路

后端这块的真实难点是"查询语义"，因此不按文件切，而切成 **构造层 → 排序/分页 → 多标签** 三步。每一步都能用同一套查询层测试独立证明对错，出问题时能立刻定位到是哪一步。

三条排序约束：

1. **测试基础设施先于任何业务代码** —— 否则每加一个测试都在重复造数据。
2. **导出晚于查询** —— 一致性靠复用，不能先有导出再回头补查询。
3. **前端晚于后端** —— 前端只是把已有能力暴露出来，先做会拿假接口空转。

## 执行顺序

```
T01 脚手架 → T02 查询构造 → T03 排序分页 → T04 多标签 → T05 字段投影 → T06 导出
                                                                        ↓
                                T11 收尾 ← T10 分页/导出入口 ← T09 筛选界面 ← T08 前端请求层
                                                      ↑
                                              T07 demo 数据（供手工验收）
```

T02→T06 是严格串行的链（每一步都在改同一份查询语义）；T08→T10 是前端链，可并行于 T07。

## 最大风险点

**T02 本身**。它同时承担"修 bug"与"改结构"：参数错位必须修掉。现状是**只要出现 `tag` 或 `collection_id`（单独使用也一样）查询就返回 0 行**，只有纯关键词与无条件查询是正确的（实测补充见 [DECISIONS.md](DECISIONS.md) §1.1），因此修复后带标签/集合的查询会从"错误"变为"正确"，并不是"既有行为不能变"。这一步做错，T03–T06 的测试会建立在错误基线上，返工成本最高。对策是把 T02 的验收写成"允许的行为变化仅限带标签/集合的查询从 0 行变为正确结果；纯关键词与无条件查询必须逐条与改前一致"，并在 T03 开始前先跑一遍 `tests/test_core.py` 确认没被污染。

**T03 的隐性冲突**（已解决）：`app.py` 现有的 `Query(60, le=200)` 会让 `limit=9999` 返回 422，而 SPEC 原先要求"夹到 200 返 200"。已确认**保留既有 422 行为**，只夹紧下限，因此 T03 不改 `app.py` 的上限约束。

## ticket ↔ commit 映射

| Ticket | commit message |
|---|---|
| T01 | `test: add shared fixtures and environment baseline` |
| T02 | `refactor: extract query builder and fix parameter binding` |
| T03 | `feat: deterministic sorting and stable pagination` |
| T04 | `feat: include and exclude tag filters` |
| T05 | `feat: expose description and tags in result cards` |
| T06 | `feat: csv export of all matching assets` |
| T07 | `feat: idempotent demo dataset` |
| T08 | `feat(web): request layer with abort and error handling` |
| T09 | `feat(web): filter sidebar and active condition chips` |
| T10 | `feat(web): pagination, export entry and hide semantic mode` |
| T11 | `docs: add submission notes` |

---

Ticket 01：测试脚手架与环境基线
**目标**
让本地能跑通现有测试，并提供一套可复用的测试夹具（临时数据目录、建库、用户、素材/标签/集合工厂），供后续所有 ticket 使用。
**背景**
SPEC §2.1、§2.2、§5.2；风险 R16（环境未就绪）、R1（CI 无 httpx）。现有测试只有 `tests/test_core.py`，数据靠各测试函数自己造，无法支撑组合筛选与跨页场景。
**修改范围**
新增 `tests/conftest.py`；本地创建 `.venv` 并安装 `.[dev]`（不入库）；不改任何生产代码。
**任务**
- 建 venv、安装依赖，跑 `pytest -q` 确认基线全绿。
- 在 `conftest.py` 顶部（任何 `keepstack` 导入之前）设置 `KEEPSTACK_DATA_DIR` 与 `KEEPSTACK_AI_ENABLED=false`，确保 `config` 单例指向临时目录。
- 提供 session 级 `init_db`、`admin_user`、`make_asset`（可指定 title / description / created_at / status / tags / collection / filename）、`make_collection` 夹具。
- 确认 `tests/test_core.py` 在共享 conftest 下仍全绿。
**验收标准**
- `uv run --no-sync python -m pytest -q` 全绿，用例数与改前一致或多 1 条。
- 用 `make_asset(created_at="2026-01-01T00:00:00Z", tags=["approved"])` 能造出被 `search.search()` 查到的素材。
- `data/` 与 `.venv/` 不出现在 `git status`。
**测试要求**
只加一条"夹具自检"用例：造 1 条带标签、指定创建时间、属于某集合的素材，断言它出现在对应查询结果里。不测夹具内部实现。
**依赖**
无。
**不包含**
不写查询层/导出/前端代码；不改 `seed.py`；不引入新依赖。

---

Ticket 02：查询构造层重构（修参数错位）
**目标**
把"条件 → SQL 片段 → 参数"收敛到单一函数成对生成，标签与集合过滤改用子查询，修掉带标签/集合条件时参数绑定错位的缺陷（单标签、单集合与组合条件同样受影响）；对外接口参数保持不变。
**背景**
SPEC §4.1、缺陷 A（实测：`tag=approved` 单独查询、`tag=approved` + `q=harbor`、`collection_id` 单独查询均返回 0 行；只有纯关键词查询正确）、风险 R3/R4。
**修改范围**
`keepstack/search.py`（`search()` 内部重构）；`keepstack/db.py`（追加 `asset_tags(tag_id, asset_id)` 复合索引）；`app.py` 不变。
**任务**
- 新增 `build_query(...)`，返回 `{from, where, params, order}`，FROM 选择、片段与参数在同一处成对追加。
- 标签、集合、媒体类型筛选改为 `EXISTS` 子查询，不再用 JOIN 承载过滤。
- 关键词**保留** `JOIN asset_fts`（`bm25()` 只能在 MATCH 生效的查询里求值；FTS 虚表每素材恰好一行，不会放大行数），`MATCH` 谓词与参数仍在同一处追加，只绑定一次。
- `COUNT(*)` 与分页 `SELECT` 共用同一份 `from/where/params`。
- 在 `db.py` 的 `SCHEMA` 里追加 `CREATE INDEX IF NOT EXISTS ... ON asset_tags(tag_id, asset_id)`。
**验收标准**
- 带标签/集合的查询返回集合与预期一致：`tag` 单独、`collection_id` 单独、`tag` + `q`、`tag` + `collection_id`、`tag` + `q` + `collection_id` 五种形态（这是本 ticket 允许的行为变化：从 0 行变为正确结果）。
- 纯关键词、无条件的查询结果与改前逐条一致（这两类原本正确，不得回归），关键词路径的查询计划与耗时不得回退（见 DECISIONS §5 T02 记录）。
- `total` 等于不分页时的结果条数。
- 索引可通过重复执行 `init_db()` 幂等创建。
**测试要求**
新增 `tests/test_filters.py` 首批用例：① 仅 tag；② tag + 关键词；③ tag + 集合；④ tag + 关键词 + 集合精确命中集合；⑤ 不存在的标签 → `total=0`；⑥ `inactive` 素材不出现；⑦ 关键词 bm25 相关性顺序；⑧ 关键词 + `limit/offset` 分页；⑨ `media_type` 过滤；⑩ 纯符号关键词的现状（`xfail`，留给 T03）。断言只看返回的 uuid 集合、顺序与 `total`，不查 SQL。①–④ 在改前均为 0 行，用例应断言修复后的预期集合，不能写成"与改前一致"。
**依赖**
Ticket 01。
**不包含**
不做多标签、不改排序语义（关键词下仍按 bm25，留给 T03）、不做分页夹紧、不动前端。

---

Ticket 03：排序语义与稳定分页
**目标**
让 `sort` 在有关键词时也生效、所有排序具备确定性 tie-break、非法分页参数按既定策略处理、纯符号关键词不再 500。
**背景**
SPEC §3-F2、§4.1（排序/分页/关键词净化）、缺陷 B 与 C、风险 R6/R10、SPEC §8 第 5 项。
**修改范围**
`keepstack/search.py`（`SORTS`、`ORDER BY`、参数夹紧、`_fts_query` 调用处）；`app.py` **只保留现状不改**（`Query(60, le=200)` 继续生效）。
**任务**
- `SORTS` 每项追加 `a.id` 同向 tie-break；未知 `sort` 回退 `newest`；删除 `bm25()` 分支。
- `limit = max(limit, 1)`、`offset = max(offset, 0)`；**上限 200 仍由 `app.py` 的 `le=200` 校验**，超出走 422。
- 关键词净化后为空串时，视为"无关键词"，不再拼 `MATCH ""`。
**验收标准**
- `q` 非空时 `sort=oldest` 的结果 == `sort=newest` 的反转。
- 3 条同秒素材跨页时，逐页取回合并无重复、无遗漏。
- `offset=-1` 返回首页且 200；`limit=0` 生效为 1；`limit=9999` 返回 422；`limit=abc` 返回 422。
- `q=!!!` 返回 200（不限制关键词）。
**测试要求**
在 `test_filters.py` 追加：① 关键词 + 升降序镜像；② 同秒数据跨页无重复无遗漏（逐页合并 == 全量，四种排序都要求主键并列）；③ 非法分页参数边界值（下限夹紧、上限 422）；④ `q=!!!` 不抛错；⑤ 四条件叠加 + 分页（五个占位符与 `LIMIT/OFFSET` 同序）。①②④⑤ 与下限夹紧通过公开函数 `search()` 断言；③ 的上限 422 由 `app.py` 的 `Query(le=200)` 在框架校验阶段产生，`search()` 里没有这条上限，故用 `pytest.importorskip("httpx")` + `TestClient` 覆盖（CI 无 httpx 时 skip）。
**依赖**
Ticket 02。
**不包含**
不做多标签；不改前端；不改 `_facets`；不改 `app.py` 的 `le=200`。

---

Ticket 04：包含与排除标签
**目标**
支持"包含全部指定标签"与"排除任一指定标签"，并保留旧 `tag` 参数作为包含的兼容别名。
**背景**
SPEC §3-F1、§4.1（交集短路、归一化）、风险 R12。
**修改范围**
`keepstack/search.py`（`build_query` 签名与标签条件）、`keepstack/app.py`（`list_assets` 新增 `include_tag: list[str]`、`exclude_tag: list[str]`）。
**任务**
- 每个包含标签一个 `EXISTS`，每个排除标签一个 `NOT EXISTS`。
- `tag` 并入 `include_tag` 集合并去重；标签名 `strip().lower()` 后去重。
- `include ∩ exclude ≠ ∅` 时直接返回 `{total:0, items:[]}`。
**验收标准**
- 两个包含标签必须同时命中；任一排除标签命中即剔除。
- 同一标签重复出现在 `include_tag` 里，结果与单次相同。
- `Approved` 与 `approved` 等价。
- 同一标签同时出现在包含与排除 → `total=0`、`items=[]`、状态 200。
- `tag=x` 与 `include_tag=x` 结果完全相同。
**测试要求**
在 `test_filters.py` 追加：① 双包含全命中；② 单排除；③ 重复标签；④ 大小写混写；⑤ 交集为空；⑥ `tag` 别名等价。断言 uuid 集合，不测内部是否"短路"。
**依赖**
Ticket 02。
**不包含**
不改前端筛选 UI；不做标签自动补全；不改 `_facets` 的统计口径。

---

Ticket 05：结果字段投影（description 与 tags）
**目标**
让列表返回的每条结果都带上 `description` 和 `tags`，并保证不引入 N+1、不影响 `total` 与分页行数。
**背景**
SPEC §3-F1、§4.2、缺陷 6（`_card()` 缺字段，导出所需字段拿不到）、风险 R5、SPEC §8 第 7 项。
**修改范围**
`keepstack/search.py`（`_card()` 与页内标签附加逻辑）。**前端不展示标签**，仅接口返回。
**任务**
- `_card()` 增加 `description`。
- 取到当前页后，用一条 `IN (...)` 批量查 `asset_tags JOIN tags`，按 asset 分组后附加 `tags`（字符串数组，按名称排序）。
- 主查询不加任何 JOIN。
**验收标准**
- 每条结果含 `description`（可为 `null`）与 `tags`（无标签时为 `[]`）。
- 同一素材的 `tags` 无重复、顺序稳定。
- 分页条数与 `total` 与 T02 一致（字段增加不改变行数）。
- 页内素材数为 N 时，附加标签只产生 1 次额外查询。
**测试要求**
在 `test_filters.py` 追加：① 带 2 个标签的素材返回两个标签且有序；② 无标签素材返回 `[]`；③ 加字段后 `total` 与 `items` 长度不变。断言只看返回结构。
**依赖**
Ticket 02。
**不包含**
不改导出端点；不改前端渲染（列表卡片仍只显示标题/类型/体积）；不把标签拼进 `title`。

---

Ticket 06：CSV 导出端点
**目标**
新增 `GET /api/assets/export`，用与列表完全相同的条件导出全部匹配素材，流式输出 UTF-8 BOM 的 CSV。
**背景**
SPEC §3-F3、§4.3、风险 R2（路由顺序）、R7（BOM）、R8（转义）、R14（审计）。
**修改范围**
`keepstack/search.py`（新增逐行生成器，复用 `build_query`，不带 limit/offset）、`keepstack/app.py`（新路由**必须声明在 `/api/assets/{uuid}` 之前**；写审计）。
**任务**
- 生成器逐行产出：BOM → 表头 `uuid,title,description,filename,media_type,tags,created_at` → 数据行。
- `tags` 用 `|` 连接（排序后），整行交 `csv.writer` 转义。
- 响应 `text/csv; charset=utf-8` + `Content-Disposition: attachment; filename=keepstack-export-<本地时间戳>.csv`。
- 成功后 `log("asset.export", detail="<n> rows")`，用 try/except 包裹，失败不影响下载。
- 零结果仍输出表头。
**验收标准**
- CSV 数据行数 == 列表 `total`；uuid 集合 == 逐页合并集合；顺序与列表一致。
- 含逗号/引号/换行的字段经 `csv.reader` 能原样还原；中文不乱码；首字节为 BOM。
- 零匹配时只有表头一行。
- 未登录 401；`/api/assets/export` 不会被 `{uuid}` 路由吃掉。
- 审计写失败时导出仍成功。
- 文件名时间戳为服务器本地时间，纯 ASCII。
**测试要求**
新增 `tests/test_api.py`（L2：直接调用路由函数并显式传 `user`，断言返回体/`headers`/`media_type`）：① 行数与集合一致；② 排序一致；③ 转义 round-trip；④ BOM 与表头；⑤ 零结果；⑥ 未登录；⑦ 审计失败降级。另加 `pytest.importorskip("httpx")` 的 L3 用例覆盖 200/401 与 Content-Type。
**依赖**
Ticket 03、04、05。
**不包含**
不导出素材文件；不做异步导出/进度；不做前端下载按钮；不把导出落盘。

---

Ticket 07：可复现的 demo 数据
**目标**
提供 `python -m keepstack demo`，幂等地造出题面场景所需的全部边界数据。
**背景**
SPEC §3-F6、风险 R13、SPEC §8 第 6 项；现有 seed 无 harbor 素材、无 approved/campaign/internal 标签。
**修改范围**
新增 `keepstack/demo.py`；`keepstack/__main__.py` 加 `demo` 分支；不改 `seed.py`。
**任务**
- 造约 40 条素材：30 条 harbor 场景（含 approved/campaign/internal 的组合）、≥3 条同一秒 `created_at` 且落在页边界、1 条 `inactive`、1 条同时含包含与排除标签、1 条只含 harbor 无标签的干扰项。
- 至少 1 条标题/描述含逗号、引号、换行；至少 1 个中文标签。
- 幂等：以固定 `filename` + `title` 判重；集合以 `name` 判重；`created_at` 用确定性常量，入库后 `UPDATE`。
- **自建 admin 用户与所需集合**，不依赖 `seed` 是否跑过。
**验收标准**
- 连跑两次，素材数、集合数、标签数不变。
- 生成后立即能用"集合 + harbor + approved/campaign − internal"跑出非空且可预期的结果。
- 素材总量使每页 12 条时 ≥ 4 页。
- 在全新数据目录（未执行过 seed）直接跑 `demo` 也能成功。
**测试要求**
新增 `tests/test_demo.py`：① 连跑两次数量不变；② 关键边界数据存在（同秒素材 ≥3、inactive ≥1、含特殊字符字段 ≥1、中文标签 ≥1）；③ 题面场景查询结果非空；④ 空库直接跑不报错。断言用 `search()` 与直接计数，不测脚本内部实现。
**依赖**
Ticket 01（夹具）；建议排在 06 之后。
**不包含**
不改 `seed.py`；不删除既有数据；不写前端；不引入新依赖。

---

Ticket 08：前端请求层与状态
**目标**
把前端筛选状态从"全是单值"改为支持多标签与页码，并给所有列表请求加上竞态保护与错误提示。
**背景**
SPEC §3-F5（前半）、§2.5、Q16、风险 R9。
**修改范围**
`web/app.js`（`state`、`loadLibrary`、`api()` 封装）；`web/index.html` 仅在必要时加占位节点。
**任务**
- `state` 扩展为 `{q, media, collection, includeTags[], excludeTags[], sort, page}`。
- 参数拼装：多值用 `URLSearchParams.append`；`limit=12`；`offset=(page-1)*12`。
- `api()` 内统一 `AbortController`，新请求前 abort 旧的，识别 `AbortError` 静默丢弃。
- 条件变更 → `page=1` 后重查。
- 请求失败时渲染可见错误提示，不清空已有结果。
**验收标准**
- 快速连点条件（间隔 <100ms）后，最终渲染结果与最后一次条件一致。
- 网络失败时页面出现提示，不白屏、不静默。
- 改任一筛选条件后自动回第一页。
- 请求 URL 中多标签以重复参数形式出现。
**测试要求**
前端零构建、无测试框架，本 ticket 不新增自动化测试；改为在 ticket 内附一份可复现的手工验证步骤（DevTools Network 面板观察请求被 cancel、URL 参数形态、断网后提示），并在 T11 汇总进手工验收清单。
**依赖**
Ticket 04。
**不包含**
不改页面布局与控件（T09）；不做分页控件与导出按钮（T10）；不改后端。

---

Ticket 09：筛选界面（侧栏 + 条件 chips）
**目标**
让用户在页面上组合出"关键词 + 集合 + 包含多个 + 排除多个"，并能看见、修改、清除全部生效条件。
**背景**
SPEC §3-F5、§2.5（facet 只返回 top 25）、Q15、SPEC §8 第 3 项。
**修改范围**
`web/index.html`（侧栏集合下拉、标签行按钮、chips 容器）、`web/app.js`（渲染与事件）、`web/styles.css`。
**任务**
- 侧栏新增集合下拉（数据源 `/api/collections`）。
- 标签 facet 每行加 `+` / `−` 两个按钮，选中态可见。
- 新增手动输入框：回车加入包含，`−` 前缀或独立按钮加入排除；标签不存在时提示且不写入。
- 顶部 chips 区展示全部生效条件（关键词、集合、每个包含标签、每个排除标签、媒体类型），每项带 `×`。
- 单个 Clear all：清空全部条件、排序回 newest、回第一页。
**验收标准**
- 四个条件同时生效时，chips 区逐项可见且与请求参数一致。
- 点某一 chip 的 `×` 只移除该条件并重查。
- Clear all 后 chips 区为空、结果回到全库第一页、排序为 newest。
- 输入不存在的标签有明确提示，且不会产生空结果。
**测试要求**
同 T08：不新增自动化测试，提供手工步骤（构造四条件、逐项移除、Clear all、输入不存在标签），并在 T11 汇总。
**依赖**
Ticket 08。
**不包含**
不做分页控件；不做导出按钮；不改后端参数；不引入前端框架。

---

Ticket 10：分页控件、导出入口与语义模式隐藏
**目标**
补齐列表页的最后三块交互：翻页、导出下载、隐藏语义搜索入口。
**背景**
SPEC §3-F5、§4.3（下载方式）、Q5（隐藏语义入口）、Q12、风险 R9（导出用条件快照）、SPEC §8 第 8 项。
**修改范围**
`web/index.html`、`web/app.js`、`web/styles.css`。
**任务**
- 分页区：上一页 / 下一页 / `第 X / Y 页` / `共 N 条`；首页时上一页禁用，末页时下一页禁用；**0 条结果时隐藏分页区并显示空态文案**。
- 导出按钮：点击瞬间对当前条件做快照 → `fetch` 带 Bearer → `Blob` → `<a download>` 触发下载；失败时提示"导出失败"。
- 从 UI 移除 Keyword/Semantic 下拉（后端接口保留）。
**验收标准**
- 每页 12 条；翻页后列表内容变化且 chips 保持不变。
- 导出的 CSV 行数 == 页面显示的总数，且与列表同序。
- 导出请求失败（如 500/断网）时出现明确提示，不跳转错误页。
- 0 条结果时看不到分页控件，只有空态文案。
- 页面上不再出现语义搜索选项。
**测试要求**
不新增自动化测试；手工步骤：翻到末页、末页禁用、导出后核对行数、断网点导出看提示、构造 0 结果看空态、确认下拉消失。T11 汇总。
**依赖**
Ticket 06、09。
**不包含**
不改后端分页语义；不做导出进度条；不恢复语义搜索适配；不在列表卡片展示标签。

---

Ticket 11：交付收尾（SUBMISSION.md 与全量验收）
**目标**
产出可交给 reviewer 的交付说明，并完成一次完整自检。
**背景**
SPEC §5.4、§5.5、题面"验证与交付"。
**修改范围**
新增根目录 `SUBMISSION.md`；更新 `docs/quiz/README.md` 的状态列；不改 README 与上游文档。
**任务**
- 写四段：运行与验证步骤、实测结果（具体数字）、主要取舍、限制与未完成项。
- 加两节：多标签 CSV 格式说明（`|` 连接 + BOM 及其对 pandas 的影响）、已知问题清单（第 2 轮定的 7–11 项）。
- 跑一遍手工验收 6 步并记录实测输出。
- 在"仅 requirements + pytest"的临时环境跑一次 `pytest -q`，确认 CI 等价环境全绿。
**验收标准**
- 他人照抄 SUBMISSION.md 的命令能从零启动并复现题面场景。
- 实测结果里的数字与实际运行一致（总数、页数、导出行数）。
- 模拟 CI 环境 `pytest -q` 全绿。
- 手工验收 6 步全部通过并有记录。
**测试要求**
不新增业务测试；执行 `uv run --no-sync python -m pytest -q` 与 `python -m pytest -q`（无 httpx 环境）两次，结果都需全绿。
**依赖**
Ticket 01–10 全部完成。
**不包含**
不改 README / ARCHITECTURE / ROADMAP / CHANGELOG；不部署；不 push、不合并（由需求方决定）。

---

## 拆分阶段确认的决定

| # | 问题 | 结论 |
|---|---|---|
| 1 | `limit>200` 是夹紧还是报错 | **保留既有 422**，不改 `Query(le=200)`；只夹紧下限 |
| 2 | demo 是否自建用户与集合 | **自建**，按 `name` 判重，不依赖 `seed` |
| 3 | 列表卡片是否展示标签 | 接口返回 `tags`，**UI 暂不展示** |
| 4 | 0 条结果时分页控件 | **隐藏**，显示空态文案 |
| 5 | 导出文件名时间戳时区 | **服务器本地时间** |
| 6 | ticket 与 commit 对应 | **1 ticket = 1 commit**，共 11 个 |

以上 6 项已回写 [SPEC.md](SPEC.md) §8，本文与 SPEC 无待确认事项。
