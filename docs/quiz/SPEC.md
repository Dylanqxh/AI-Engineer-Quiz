# 开发 Spec：素材组合筛选、稳定分页与 CSV 导出

| 项目 | 内容 |
|---|---|
| 状态 | 已确认；实现细节见 §8，任务拆分见 [TICKETS.md](TICKETS.md) |
| 依据 | README（题面）、`ARCHITECTURE.md`、`keepstack/` 全部模块、`web/`、`tests/test_core.py`、`.github/workflows/ci.yml`、git 历史 |
| 范围 | 只描述"要做什么、改哪里、怎么验"，不含实现代码 |
| 目录约定 | 本题相关文档统一放在 `docs/quiz/`，后续补充文档放同一目录 |

---

## 1. 题目目标

在现有 Keepstack（FastAPI + SQLite/FTS5 + 原生 JS）上补齐一条完整的"检索 → 分页浏览 → 导出清单"链路，使内容运营能在一个页面里完成：

> 在指定集合内搜索 `harbor`，同时带 `approved` 和 `campaign` 标签、排除 `internal` 标签，按创建时间排序，逐页查看，并把**全部**匹配结果导出成 CSV。

交付物 = 可运行的代码 + 可复现的数据 + 自动化测试 + `SUBMISSION.md`。

---

## 2. 已知信息

### 2.1 运行方式（题面给定，已验证环境可用）

```bash
uv venv --python 3.12
uv pip install -e '.[dev]'          # dev extra = pytest + httpx
export KEEPSTACK_AI_ENABLED=false
export KEEPSTACK_OCR_ENABLED=false
uv run --no-sync python -m keepstack seed
uv run --no-sync python -m keepstack      # http://localhost:8000, admin/admin
```

- 本机现状：Python 3.13.14 + uv 0.13.5 已装；**无 venv、fastapi/Pillow/pytest 均未安装**；`data/` 不存在（已被 `.gitignore` 忽略）。
- 入口：`keepstack/__main__.py`，已有子命令 `seed` / `reindex` / `gc`，默认启动 uvicorn（`KEEPSTACK_HOST/PORT`）。
- 配置：`keepstack/config.py`，全部走 `KEEPSTACK_*` 环境变量，默认值可零配置启动。

### 2.2 测试方式

```bash
uv run --no-sync python -m pytest -q
```

- 现有唯一测试文件 `tests/test_core.py`，在模块导入前用 `os.environ` 把 `KEEPSTACK_DATA_DIR` 指向临时目录、关闭 AI，`setup_module` 调 `init_db()`。**没有 API 级测试，没有任何 `TestClient` 用法。**
- **CI 事实（重要）**：`.github/workflows/ci.yml` 在 Python **3.10 和 3.12** 上跑，安装命令是 `pip install -r requirements.txt pytest` —— 即**只装运行时依赖 + pytest，不装 `.[dev]`，因此 CI 里没有 `httpx`**。而 `fastapi.testclient.TestClient` 依赖 httpx。这决定了测试分层策略（见 §5.2 与 §7-R1）。

### 2.3 已有数据模型（`keepstack/db.py`）

| 表 | 关键列 | 与本题的关系 |
|---|---|---|
| `assets` | `id, uuid, title, description, filename, media_type, status, created_at, size` | 结果集与导出字段来源 |
| `tags` | `id, name`（**UNIQUE，全部小写**） | 标签完整名匹配、大小写沿用现状 |
| `asset_tags` | `(asset_id, tag_id)` 复合主键 | 包含/排除的判定依据；已有 `PRIMARY KEY(asset_id, tag_id)`，无 `tag_id` 前导索引 |
| `collection_assets` | `(collection_id, asset_id)` | 集合筛选 |
| `asset_fts` | FTS5 虚表，`tokenize='porter unicode61'`，列 `title/description/alt_text/filename/tags/metadata_text/custom_text` | 关键词检索，`rowid = assets.id` |

索引现状：`assets(sha256)`、`(status)`、`(media_type)`、`(created_at)`；`asset_tags` 只有主键。

### 2.4 已有接口（`keepstack/app.py`）

| 方法 | 路径 | 现有参数 | 备注 |
|---|---|---|---|
| GET | `/api/assets` | `q, media_type, tag, collection_id, status, sort, mode, limit(≤200), offset` | 需登录；`mode=semantic` 走另一条路径 |
| GET | `/api/assets/{uuid}` | — | **注册在 `/api/assets` 之后**，Starlette 按注册顺序匹配 |
| PATCH | `/api/assets/{uuid}` | `title/description/alt_text/...` | 改完调 `reindex_fts` + `reindex_embedding` |
| POST/DELETE | `/api/assets/{uuid}/tags[/{name}]` | — | 加/删标签后调 `reindex_fts`（删标签不重建 embedding） |
| GET | `/api/tags`、`/api/collections` | — | 前端下拉/补全的数据源 |

### 2.5 已有前端（`web/`，零构建）

- `app.js` 的 `state = {token, user, q, mode, media, tag, sort, collection}`，**全是单值**。
- `loadLibrary()` 写死 `limit=120`，无分页；`renderGrid()` 只显示标题/类型/体积；`renderFacets()` 渲染媒体类型与 top 标签；`#active-filter` 是**只能显示一个条件**的 chip。
- `api()` 封装：401 自动登出；`content-type` 含 json 才解析，否则返回 `Response`。
- 搜索输入 250ms debounce 后直接发请求，**无竞态保护**。
- 列表 `grid` 用 `repeat(auto-fill, minmax(200px,1fr))`，列数随窗口变化。

### 2.6 已确认的缺陷（实测）

| # | 缺陷 | 证据 |
|---|---|---|
| 1 | `join` 拼在 `WHERE` 前，`params` 却按 `[status,q,media,tag,collection]` 传 → 占位符与值错位 | 复刻拼装后 `tag=approved` 单独查询返回 0 行（期望 1 行）；`collection_id` 单独查询同样为 0 行，只有纯关键词查询正确 |
| 2 | 纯符号关键词 → `_fts_query` 返回 `""` → `MATCH ''` 抛 `OperationalError` → 500 | sqlite 实测报 `fts5: syntax error near ""` |
| 3 | `q` 非空时 `order` 被 `bm25()` 覆盖，`sort` 失效 | `search.py:71` |
| 4 | `ORDER BY created_at` 无 tie-break，同秒数据跨页重复/遗漏 | `search.py:20-24, 79` |
| 5 | `OFFSET -5` 被 SQLite 当 0，静默返回首页 | sqlite 实测 |
| 6 | `_card()` 无 `description`、`tags` | `search.py:155-170`，导出所需字段拿不到 |

### 2.7 业务规则（题面原文归纳）

- 四类条件取**交集**，只返回 `status='active'`。
- 关键词沿用现有 FTS 字段与分词；**空白输入 = 不限制**。
- 包含标签 = **全部命中**；排除标签 = **命中任一即排除**；标签按**完整名称**匹配，大小写沿用现状（小写）；**重复标签不影响结果**；**同一标签同时包含与排除 → 结果为空**。
- 有关键词时**也遵守所选排序**；分页需"上一页/下一页 + 匹配总数"；**数据不变时排序稳定**。
- 改筛选/排序 → 回第一页；快速切换 → 最终结果对应最新条件。
- 导出**全部匹配**、排序与列表一致、不受当前页限制；字段至少含 `uuid,title,description,filename,media_type,tags,created_at`；支持中文与字段内逗号/引号/换行；零结果仍出表头；沿用登录鉴权；失败要提示。
- 修改标题/描述/标签后，下一次查询与导出必须反映。
- 只验收关键词搜索，语义搜索入口可隐藏；不要求模型接入、异步导出、实时订阅、线上部署、跨请求快照。

---

## 3. 需求拆解

### F1 组合筛选（后端）

- **要做什么**：`/api/assets` 支持 `include_tag`（可重复）、`exclude_tag`（可重复）、`collection_id`、`media_type`、`q` 任意组合取交集；`tag` 保留为 `include_tag` 的兼容别名；强制 `status='active'`。
- **影响哪里**：`keepstack/search.py`（`search()` 与查询构造）、`keepstack/app.py`（`list_assets` 签名）。
- **如何判断完成**：单测覆盖"关键词+集合+包含2+排除1"精确命中集合；重复标签不改变结果；包含∩排除 → `total=0` 且 `items=[]`；`inactive` 素材不出现在任何组合里；`tag=x` 与 `include_tag=x` 结果完全相同。

### F2 排序与稳定分页（后端）

- **要做什么**：`sort` 白名单生效（`newest/oldest/name/largest`），**有关键词时同样生效**（去掉 bm25）；每种排序追加 `a.id` 同向 tie-break；`offset<0`、`limit<1` 夹紧后返 200，`limit>200` 与类型错误沿用框架 422（保持既有 API 报错行为）。
- **影响哪里**：`search.py`（`SORTS`、`ORDER BY`、参数夹紧）、`app.py`（**保留** `limit` 的 `le=200` 约束）。
- **如何判断完成**：同秒 3 条素材跨页时，逐页合并无重复无遗漏；`oldest` 结果 == `newest` 反转；`offset=-1` 返回首页且 200；`limit=0` 夹到 1；`limit=9999` 返回 422（与改前一致）；`limit=abc` 返回 422。

### F3 CSV 导出（后端）

- **要做什么**：新增 `GET /api/assets/export`，接收与列表**完全相同**的筛选/排序参数，忽略 `limit/offset`，流式输出 CSV（UTF-8 BOM），多标签用 `|` 连接，零结果出表头，成功写 `asset.export` 审计。
- **影响哪里**：`app.py`（新路由，**必须声明在 `/api/assets/{uuid}` 之前**）、`search.py`（导出复用同一 `build_query`，新增取全部匹配的函数）。
- **如何判断完成**：CSV 行数 == 列表 `total`；uuid 集合与逐页合并集合完全相等；顺序与列表一致；含逗号/引号/换行/中文的字段被正确引号转义且能被 `csv.reader` 原样读回；零结果只有表头；未登录 401；`Content-Type: text/csv; charset=utf-8` 且带 `Content-Disposition`；文件名时间戳取**服务器本地时间**。

### F4 修改后一致性

- **要做什么**：确认 PATCH 标题/描述、加标签、删标签后，FTS 索引与筛选结果同步；若发现缺口则补 `reindex` 调用。
- **影响哪里**：`app.py` 的 `update_asset` / `add_tag` / `remove_tag`（预计无需改动，靠测试锁定）。
- **如何判断完成**：改标题 → 新关键词命中、旧关键词不再命中；加标签 → 包含筛选命中；删标签 → 不再命中；三者在导出里同样体现。

### F5 列表页交互（前端）

- **要做什么**：侧栏新增"集合"下拉；标签行加 `+`/`−` 按钮（包含/排除）；加手动输入框补漏（facet 只有 top 25）；顶部条件 chips 区（每项 `×` + Clear all）；分页控件（上一页/下一页 + 第 X/Y 页 + 总数）；导出按钮；加载失败/下载失败提示；`AbortController` 竞态保护；筛选/排序变更回第一页；零结果时隐藏分页区并显示空态文案。
- **影响哪里**：`web/index.html`、`web/app.js`、`web/styles.css`。
- **如何判断完成**：页面能展示当前全部生效条件并逐项移除；点 Clear all 后关键词、集合、标签、媒体类型全清、排序回 newest、回第一页；每页 12 条；快速连点标签后最终渲染结果与最后一次条件一致；导出按钮用点击瞬间条件快照；断网/500 时有可见提示而非白屏；接口返回 `tags` 但列表卡片**暂不展示标签**（仅导出与详情使用）；0 条结果时分页区隐藏、显示空态文案。

### F6 可复现数据

- **要做什么**：新增幂等脚本 `python -m keepstack demo`，构造题面场景数据。
- **影响哪里**：新增 `keepstack/demo.py`，`__main__.py` 加一个分支。
- **如何判断完成**：连跑两次不产生重复素材；**不依赖 `seed` 是否跑过**（自建 admin 用户与所需集合，已按 `name` 判重）；生成数据满足：≥3 条同秒 `created_at` 且跨页边界、≥4 页总量、含逗号/引号/换行的标题或描述、中文标签、1 条 `inactive`、1 条同时命中包含与排除的素材、1 条只有 `harbor` 无标签的干扰项。

### F7 测试与交付文档

- **要做什么**：新增 `tests/test_filters.py`（查询层）与 `tests/test_api.py`（路由层）；写 `SUBMISSION.md`（四段 + 多标签格式 + 已知问题）。
- **影响哪里**：`tests/`、仓库根目录。
- **如何判断完成**：`pytest -q` 全绿且**在 CI 的安装集（无 httpx）下也能全绿**；SUBMISSION.md 的命令可被他人照抄复现。

---

## 4. 实现思路

### 4.1 查询层：单一构造入口（`search.py`）

引入一个内部结构，把"条件 → SQL 片段 → 参数"三者**在同一处生成**，从结构上消灭错位：

```
QuerySpec = {
  from:   str,              # "assets a" 或 "assets a JOIN asset_fts ..."
  where:  [str, ...],       # 依次追加，import 条件与参数同块生成
  params: [Any, ...],       # 与 from/where 的占位符严格同序生成
  order:  str,              # 白名单取值 + id tie-break
}
build_query(q, media_type, include_tags, exclude_tags, collection_id, status, sort) -> QuerySpec
```

- 标签与集合用子查询，**不用 JOIN 承载筛选**（关联条件在片段内部，不会给外层加行）：
  - 包含：每个标签一个 `EXISTS (SELECT 1 FROM asset_tags at JOIN tags t ON t.id=at.tag_id WHERE at.asset_id=a.id AND t.name=?)`
  - 排除：每个标签一个 `NOT EXISTS (...)`（同上）
  - 集合：`EXISTS (SELECT 1 FROM collection_assets ca WHERE ca.asset_id=a.id AND ca.collection_id=?)`
  - 状态：`a.status = ?`，值固定 `active`
  - 关键词：**保留** `JOIN asset_fts ON asset_fts.rowid = a.id` + `asset_fts MATCH ?`。`bm25()` 只能在 MATCH 生效的查询里求值；FTS 虚表每素材恰好一行，不放大行数。若改成 `EXISTS` 子查询再用相关子查询取 rank，驱动表会从 FTS 变成 `assets`，关键词查询退化为全库扫描（2 万条实测 0.2 ms → 1227 ms，见 DECISIONS §5）。代价是 `QuerySpec` 需要携带 `from`。
- **短路**：`include_tags ∩ exclude_tags ≠ ∅` 时直接返回 `{total:0, items:[]}`，不查库（题面要求"返回空结果"）。
- 标签名归一：`strip().lower()` 后**去重**（题面"重复标签不影响结果"）。
- 关键词净化：沿用 `_fts_query()` 的字符过滤规则；**净化后为空串则视为"无关键词"**（与空白输入等价），不再拼 `MATCH ""`。
- 排序：`SORTS` 只保留 `newest/oldest/name/largest`，每项显式带 `id` 同向 tie-break（如 `a.created_at DESC, a.id DESC`）；未知 `sort` 回退 `newest`。
- 分页：`limit = max(limit, 1)`（上限 200 仍由 `app.py` 的 `Query(le=200)` 校验，超出走框架 422，保持既有报错行为）、`offset = max(offset, 0)`；`total` 与 `items` 用**同一份** `where/params` 计算。

### 4.2 结果卡片：补字段但不引入 N+1

`_card()` 增加 `description`；`tags` 采用"先取当前页的 id 列表，再用一条 `IN (...)` 批量查 `asset_tags JOIN tags` 并按 asset 分组"的方式附加，**不在主查询里 JOIN 标签**（否则会破坏 `COUNT(*)` 与分页行数）。

### 4.3 导出：复用而非复制

```
export_all(filters...) -> Iterator[list[str]]   # 逐行 yield，内部 fetchmany 游标
```

- `build_query()` 产出的 `where/params/order` 直接复用，**只去掉 limit/offset**，因此"导出一致性"是结构性保证。
- 路由 `GET /api/assets/export` **必须注册在 `/api/assets/{uuid}` 之前**（Starlette 顺序匹配，否则 `uuid="export"` 会 404）。
- 输出：`StreamingResponse(generator, media_type="text/csv; charset=utf-8")`，生成器第一行先 `yield "\ufeff"` 再写表头；用 `csv.writer` 写 `io.StringIO` 再逐行 yield（保证换行/引号按 RFC4180 转义）。
- 表头固定：`uuid,title,description,filename,media_type,tags,created_at`；`tags` 用 `"|".join(sorted(names))`（排序保证同一素材多次导出稳定）。
- 文件名：`keepstack-export-YYYYMMDD-HHMMSS.csv`，时间戳取**服务器本地时间**，纯 ASCII。
- 审计：`log("asset.export", user=user, detail=f"{n} rows", ip=client_ip(request))`。**审计失败不得影响导出**（try/except 包裹）。

### 4.4 接口关系

```
浏览器 ──GET /api/assets?q&media_type&collection_id&include_tag*&exclude_tag*&sort&limit&offset──▶ list_assets
                                                                                                  │
                                                                              build_query() ◀─────┤
                                                                                    │             │
                                                                                    ▼             ▼
                                                                              COUNT(*)       SELECT page
                                                                                                  │
                                                                              attach_tags(page) ──┘
浏览器 ──GET /api/assets/export?<同上一组参数，无 limit/offset>──▶ export_assets ──build_query()──▶ 流式 CSV
```

### 4.5 边界情况清单（实现时逐条对照）

| 场景 | 期望 |
|---|---|
| `q=""` / `q="   "` | 不限制关键词 |
| `q="!!!"` | 不限制关键词（不 500） |
| `q="harbor's"` | 按现有分词处理（`harbor` + `s*`），**不额外改造** |
| `include_tag` 与 `exclude_tag` 有交集 | `total=0`，200 |
| 同一标签在 `include_tag` 里出现两次 | 结果不变 |
| 标签大小写不同（`Approved` vs `approved`） | 归一后等价 |
| 标签不存在 | `total=0`（不报错） |
| `collection_id` 不存在 | `total=0` |
| `collection_id=0` | 视为不限制（沿用现有 falsy 语义） |
| `offset` 超总数 | 空 `items` + 真实 `total`，200 |
| `limit=0` / 负数 | 夹到 1 |
| `limit>200` | 422（框架校验，与改前一致） |
| `limit=abc` | 422（框架） |
| 零匹配导出 | 只有表头 + BOM |
| 字段含 `,` `"` `\n` | 引号包裹、`"` 双写，可被 `csv.reader` 还原 |
| 未登录访问导出 | 401 |

---

## 5. 测试与验收

### 5.1 命令

```bash
uv run --no-sync python -m pytest -q                     # 全量
uv run --no-sync python -m pytest tests/test_filters.py -q
uv run --no-sync python -m pytest tests/test_api.py -q
python -m pytest -q                                      # 模拟 CI 安装集（仅 requirements + pytest）
```

### 5.2 分层策略（为兼容 CI 无 httpx）

| 层 | 方式 | 依赖 | 覆盖 |
|---|---|---|---|
| L1 查询层 | 直接调 `search.search()` / `search.build_query()`，测试内自建数据 | 无额外依赖 | 组合筛选、短路、去重、夹紧、排序稳定性 |
| L2 路由层 | **直接调用路由函数**并显式传 `user={...}`（`Depends` 只在框架内生效，函数本身可直接调），断言返回体与 `Response` 的 `headers/media_type/status_code` | 无额外依赖 | 导出内容、表头、BOM、Content-Type、401 逻辑 |
| L3 HTTP 层 | `pytest.importorskip("httpx")` + `TestClient` | httpx（仅本地 dev extra 有） | 端到端 200/401/422 |

L3 用 `importorskip` 保证 CI 不红、本地更严；**CI 必绿的覆盖由 L1+L2 提供**。

### 5.3 关键场景矩阵（对应题面点名的 5 类）

| # | 场景 | 断言 |
|---|---|---|
| 1 | 组合筛选：`q=harbor` + 集合 + `include=approved,campaign` + `exclude=internal` | 返回集合 == 预期 uuid 集；顺序符合 sort |
| 2 | 包含∩排除同标签 | `total==0`，`items==[]` |
| 3 | 重复标签 / 大小写混写 | 结果与单次、小写一致 |
| 4 | 多页 | `total` 正确；逐页 uuid 合并 == 全量；无重复无遗漏 |
| 5 | 相同创建时间跨页 | 同上，且 `oldest` == `newest` 反转 |
| 6 | 导出一致性 | CSV 行数 == `total`；uuid 集合 == 分页合并；顺序一致 |
| 7 | CSV 转义 | 含 `,` `"` `\n` 的字段 round-trip；中文不乱码；有 BOM |
| 8 | 零结果导出 | 仅表头 |
| 9 | 修改后 | PATCH/加标签/删标签后查询与导出同步 |
| 10 | 非法参数 | `offset=-1`→首页、`limit=0`→1、`limit=9999`→422、`limit=abc`→422 |
| 11 | 特殊字符 | `q=!!!` 不 500 |
| 12 | 鉴权 | 未登录列表/导出均 401 |

### 5.4 手工验收（对照题面业务场景）

1. `python -m keepstack demo` → 启动 → 登录 `admin/admin`。
2. 选集合 → 输入 `harbor` → 侧栏点 `+approved` `+campaign` `−internal` → 确认 chips 显示四个条件、总数与预期一致。
3. 切 `Oldest` → 第一页内容变化且为升序；翻到最后一页再翻回，无重复条目。
4. 点导出 → 文件下载成功；Excel 打开中文正常；行数 == 页面总数。
5. 打开某条素材改标题/加标签 → 返回列表 → 结果与导出均反映修改。
6. 断网后点导出 → 出现"导出失败"提示（不是静默或跳错误页）。

### 5.5 验收标准（Definition of Done）

- `pytest -q` 全绿，且在"仅 requirements + pytest"环境下同样全绿。
- 题面 4 个功能点 + 5 类测试要求全部有对应断言。
- 手工场景 1–6 全部通过。
- 导出/列表在数据不变时**逐条一致**（同序、同集合）。
- `SUBMISSION.md` 含：运行与验证步骤、实测数字、主要取舍、限制与未完成项、多标签格式、已知问题（7–11 项）。
- 提交历史保留上游，**1 ticket = 1 commit**（共 11 个，见 [TICKETS.md](TICKETS.md)），不 squash/amend/rebase。

---

## 6. 不做什么

- 不引入运行时依赖；不加前端构建步骤/框架；不改数据库 schema（**仅新增一个 `asset_tags(tag_id, asset_id)` 索引**）。
- 不修第 2 轮定下的 7–11 项（删标签不重建 embedding、facets 不联动、`status` 可任意指定、语义搜索忽略筛选、分词规则），只写进 SUBMISSION.md。
- 不适配语义搜索（入口从 UI 隐藏，后端保留）。
- 不做异步导出、进度条、断点续传、跨请求快照、权限体系改造、线上部署。
- 不改 `README.md` / `ARCHITECTURE.md` / `ROADMAP.md` / `CHANGELOG.md` / `seed.py`。
- 不做相关性排序优化、不做标签自动补全后端、不做导出文件存储。

---

## 7. 风险点

| # | 风险 | 说明与对策 |
|---|---|---|
| **R1** | **CI 没有 httpx** | CI 只装 `requirements.txt + pytest`。若测试直接 `from fastapi.testclient import TestClient`，CI 必红。→ 用 L1/L2 覆盖必测项，L3 用 `importorskip("httpx")`。**这是最容易踩且最容易被忽略的坑。** |
| R2 | 路由注册顺序 | `/api/assets/export` 若加在 `{uuid}` 之后会被当成 uuid → 404。→ 显式插在 `{uuid}` 路由之前，并加一条测试固定该行为。 |
| R3 | 参数绑定错位复发 | 只要"片段"和"参数"分两处维护就会重演。→ 强制 `build_query` 同函数内成对生成，测试里加"tag+q+collection 同时存在"的用例。 |
| R4 | `total` 与分页不一致 | 用 JOIN 承载筛选会让 `COUNT(*)` 膨胀。→ 全用 `EXISTS`；测试断言"逐页合并 == 全量"。 |
| R5 | `_card` 加 tags 引入 N+1 或影响行数 | 主查询 JOIN 标签会改变行数。→ 页内批量 `IN` 查询，与主查询分离。 |
| R6 | FTS 空串 500 | `MATCH ''` 直接抛异常。→ 净化后为空即视为无关键词，并加 `q=!!!` 回归用例。 |
| R7 | BOM 与工具兼容 | `utf-8-sig` 会让 pandas 默认读取的第一列名带 `\ufeff`。→ 在 SUBMISSION.md 明确写出并给规避方式。 |
| R8 | Excel 打开 CSV 的换行/逗号 | 手写拼接必然出错。→ 只用 `csv.writer`，并做 round-trip 测试。 |
| R9 | 竞态导致"结果与条件不符" | 250ms debounce + 快切标签。→ `AbortController` 统一在 `api()`，识别 `AbortError` 静默；导出用条件快照。 |
| R10 | 排序不稳定被隐藏测试打中 | 同秒数据在 SQLite 中顺序未定义。→ 所有排序都带 `id` tie-break，并测 ASC/DESC 镜像。 |
| R11 | Python 3.10 兼容 | CI 矩阵含 3.10。→ 不用 3.11+ 语法（`except*`、`typing.Self` 等），类型注解保持 `from __future__ import annotations`。 |
| R12 | `tag` 别名语义 | `tag` 与 `include_tag` 同时出现时若语义不清会产生歧义。→ 定义为"合并进 include 集合并去重"。 |
| R13 | demo 脚本非幂等 | 重复执行会产生重复素材/集合。→ 以固定 `filename`+`title` 判重，`created_at` 用确定性常量；集合用 `name` 判重。 |
| R14 | 审计写失败阻断导出 | `log()` 抛异常会让下载 500。→ try/except 包裹，只降级为无审计。 |
| R15 | facets 计数被误读为"当前匹配数" | 题面允许不联动，但禁止误标。→ 侧栏标题保持 `Top tags`（全库口径），不改成 `Matches`；如需显示匹配数只放在分页区。 |
| R16 | 本地环境未就绪 | 无 venv、无依赖。→ 实现第一步先 `uv venv` + `uv pip install -e '.[dev]'`，不产生提交。 |

---

## 8. 实现细节确认记录

原 4 项默认取值已于拆分 ticket 阶段确认，另在拆分过程中新增 6 项，一并记录：

| # | 问题 | 最终决定 | 备注 |
|---|---|---|---|
| 1 | `q` 净化后为空（如 `!!!`） | 视为无关键词，返回全部筛选结果 | 与"空白 = 不限制"一致 |
| 2 | 导出的 `status` | 忽略客户端传入值，强制 `active` | 题面"只返回 active 素材" |
| 3 | 标签输入框输入不存在的标签 | 提示"标签不存在"，不写入筛选 | 避免静默 0 条被当成 bug |
| 4 | demo 数据规模 | 约 40 条（30 条 harbor 场景），每页 12 条 → 4 页 | 覆盖跨页与同秒场景 |
| 5 | `limit>200` 的行为 | **保留既有 422**（不改 `Query(le=200)`） | 只夹紧下限（`limit<1`、`offset<0`），上限沿用原 API 报错行为 |
| 6 | demo 脚本是否自建用户与集合 | 自建 admin 与所需集合，按 `name` 判重 | 不依赖 `seed` 是否执行过 |
| 7 | 列表卡片是否展示标签 | 接口返回 `tags`，UI 暂不展示 | 仅供导出与详情使用 |
| 8 | 0 条结果时分页控件 | 隐藏分页区 + 显示空态文案 | 避免"第 1/0 页"这类无意义展示 |
| 9 | 导出文件名时间戳时区 | 服务器本地时间 | 纯 ASCII 文件名 |
| 10 | ticket 与 commit 的对应 | **1 ticket = 1 commit**（共 11 个） | 取代原"约 7 个语义 commit"的粒度描述 |

---

## 附：已锁定的产品决策（摘要）

| 层 | 决策 |
|---|---|
| 目标 | 按 README 交付测试题；档位 B（重构查询层 + 完整错误处理 + 竞态 + 5 类场景测试 + SUBMISSION.md） |
| 边界 | 6 修（参数错位、`MATCH ""` 500、bm25 覆盖排序、无 tie-break、负 offset、`_card` 缺字段）／5 记录（只写文档） |
| 技术栈 | 运行时零新增依赖；前端原生 JS 零构建；schema 不改，仅加一个索引 |
| 数据 | 新增独立幂等脚本 `python -m keepstack demo`，`seed.py` 不动 |
| 语义搜索 | 从 UI 隐藏，后端保留，文档注明不在验收范围 |
| 查询参数 | 重复参数 `include_tag` / `exclude_tag`，旧的 `tag` 作为 include 兼容别名 |
| SQL | 每个标签一个 `EXISTS` / `NOT EXISTS`，包含∩排除 ≠ ∅ 时短路返回空 |
| 排序 | 彻底放弃 bm25，一律按所选排序；追加 `id` 同向 tie-break；保留 `name`/`largest` |
| 分页 | 保持 `limit/offset`（默认 60、上限 200）；`offset<0`、`limit<1` 夹紧返 200；`limit>200` 与非数字沿用框架 422；超界返回空页 + 真实 total |
| 导出端点 | `GET /api/assets/export`，声明在 `{uuid}` 之前，忽略 `limit/offset`，与列表共用 `build_query()` |
| 下载方式 | `fetch` + Bearer → `Blob` → `<a download>`，失败弹明确提示 |
| CSV 格式 | `\|` 连接多标签，字段交 `csv` 模块转义；UTF-8 带 BOM；ISO 时间原样；流式输出；零结果出表头；写 `asset.export` 审计；ASCII 文件名 |
| 筛选 UI | 侧栏标签行 `+`/`−` + 手动输入框补漏（facet 只有 top 25）；集合下拉；媒体类型单选 |
| 清除 | 单个 Clear all + 每个 chip 的 `×` |
| 每页条数 | 12（seed 24 条 → 2 页） |
| 竞态 | `AbortController` 统一封装在 `api()`；导出用点击瞬间的条件快照 |
| 交付 | 分支 `feature/composite-filter-export`；**1 ticket = 1 commit**（11 个，见 [TICKETS.md](TICKETS.md)），测试先行；SUBMISSION.md 四段 + 多标签格式 + 已知问题；README 与上游文档一字不改 |
