# SPEC：素材组合筛选、分页与 CSV 导出

本文是动手前写下的规格，用来固定题目里没有说死的语义、接口契约和验收方式。
实现与测试以本文为准；实现过程中如有调整，会在这里以新提交更新。

## 1. 现状核查（改动前用探针脚本实测）

| # | 现象 | 影响 |
| --- | --- | --- |
| D1 | `limit=-1` 返回全部素材，`offset` 可为负 | 非法分页参数未处理 |
| D2 | 关键词只含符号（如 `!!!`）时生成空 FTS 查询，SQLite 抛 `fts5: syntax error`，接口 500 | 特殊字符输入未处理 |
| D3 | 有关键词时固定按 `bm25` 排序，忽略 `sort` | 违反"有关键词时也遵守所选排序" |
| D4 | 排序只按 `created_at`，相同时间的先后顺序没有保证 | 可能跨页重复或遗漏 |
| D5 | 只支持单个 `tag`，没有排除标签 | 组合筛选缺失 |
| D6 | 全文检索把 `campaign-2025` 分词为 `campaign` / `2025` | 标签若走 FTS 会误匹配，必须查 `tags` 表做整名匹配 |
| D7 | `status` 作为查询参数公开，可查到已删除素材 | 违反"只返回 active 素材" |
| D8 | 前端 `api()` 传 `json` 时不设 `method`，`fetch` 以 GET 携带 body 直接抛错 | 页面无法登录、无法添加标签 |
| D9 | 侧栏 Media type / Top tags 数字是全库统计，标题未说明 | 可能被误读为当前匹配数 |
| D10 | 没有导出接口；若新增 `/api/assets/export`，会被 `/api/assets/{uuid}` 先匹配成 404 | 路由需注册在详情路由之前 |

范围外但观察到的问题记入 `SUBMISSION.md`，不在本次修改。

## 2. 筛选语义

所有条件取交集，且固定 `status = 'active'`。

| 条件 | 参数 | 语义 |
| --- | --- | --- |
| 关键词 | `q` | 沿用现有 FTS 字段与分词（`porter unicode61`，每个词做前缀匹配，词之间 AND）。`q.strip()` 为空表示不限制。非空但去掉符号后没有可检索词（如 `!!!`）时返回 0 条，不报错 |
| 集合 | `collection_id` | 不传表示不限制；集合不存在时返回 0 条 |
| 包含标签 | `tags`（可重复） | 必须包含全部指定标签 |
| 排除标签 | `exclude_tags`（可重复） | 含任意一个即排除 |
| 素材类型 | `media_type` | 保留原有筛选，同样用于导出 |

标签规则：

- 按完整名称匹配，查 `tags` 表，不走 FTS。
- 沿用现有大小写处理：入库时 `strip().lower()`，查询时同样处理。
- 重复标签去重后再计算；空白标签忽略。
- 同一标签同时出现在包含和排除中，直接返回 0 条。
- 旧参数 `tag`（单个）继续可用，并入包含标签。

## 3. 排序与分页

- `sort`：`newest`（默认）、`oldest`，另保留原有的 `name`、`largest`。有关键词时同样按 `sort` 排序，不再按相关性。
- 每种排序都以主键 `a.id` 作最终排序键，方向与主排序一致。这样数据不变时顺序全序、稳定，相同 `created_at` 也不会跨页重复或遗漏。
- 分页用 `limit` + `offset`，返回 `total`。`limit` 取值 1–200（默认 60），`offset ≥ 0`，越界返回 422。`offset` 超出总数时返回空 `items` 和正确的 `total`。
- `mode=semantic` 保留在 API 中但不在页面展示（题目只验收关键词搜索）。

## 4. CSV 导出

- `GET /api/assets/export`，参数与列表相同（不含 `limit` / `offset` / `mode`）。需要登录，与列表共用同一个条件构造函数和排序，导出全部匹配结果。
- 列：`uuid,title,description,filename,media_type,tags,created_at`。
- 多标签：按名称排序后用 `;` 连接（见下方注）。
- 编码 UTF-8 带 BOM（Excel 打开中文不乱码），行尾 `\r\n`，用标准库 `csv` 处理逗号、引号和换行。零条结果时仍输出表头。
- 响应 `Content-Disposition: attachment; filename="keepstack-export-<UTC时间>.csv"`，并写一条审计日志。
- 页面用 `fetch` 带 `Authorization` 头下载（普通链接带不上 Bearer token），失败时提示。

注：现有标签接口不限制字符，理论上标签名可能包含 `;`。导出时 `;` 只作分隔符，不做转义，这一点在交付说明里注明。

## 5. 前端

- 修复 D8：`api()` 传 `json` 且未指定方法时默认 POST。
- 筛选区：关键词、集合下拉、素材类型下拉、包含标签与排除标签（回车添加，带已有标签提示）、排序、每页条数。
- 生效条件以 chip 展示，单个可移除，另有"Clear all"。
- 修改任何条件或排序后回到第一页。
- 每次请求编号，并用 `AbortController` 取消上一个请求；只渲染最新一次请求的结果，避免慢的旧响应覆盖新结果。
- 状态：加载中、空结果、加载失败（含重试）分别提示。
- 分页：上一页、下一页、"第 x / y 页 · 共 N 条匹配"。
- 侧栏统计改名为全库统计，避免被误读为当前匹配数（D9）。
- 隐藏语义搜索入口。

## 6. 验收与测试映射

可复现数据：`keepstack/scenario.py` 定义固定的 harbor 场景，`python -m keepstack seed-scenario` 生成同一份数据，测试也直接使用它。

| 需求 | 测试（`tests/test_search_export.py`） |
| --- | --- |
| 组合筛选（关键词 + 集合 + 包含 + 排除 + 类型） | `test_business_scenario_combined_filters`、`test_each_condition_narrows_results`、`test_media_type_filter_combines_with_scenario` |
| 标签整名匹配、大小写、去重、包含与排除冲突 | `test_tag_match_is_whole_name_not_fts_token`、`test_tag_case_whitespace_and_duplicates_are_normalised`、`test_tag_both_included_and_excluded_returns_nothing` |
| 只返回 active | `test_only_active_assets` |
| 有关键词时遵守排序 | `test_keyword_search_respects_sort` |
| 多页结果、相同创建时间无重复无遗漏 | `test_paging_with_equal_created_at_has_no_gaps_or_repeats`、`test_paging_is_repeatable`、`test_offset_past_the_end_returns_empty_page_with_total` |
| 非法分页参数、特殊字符 | `test_invalid_paging_params_are_rejected`、`test_punctuation_only_query_returns_nothing_not_500`、`test_fts_syntax_characters_are_treated_as_text`、`test_cjk_keyword` |
| 导出与列表一致、表头、转义、零条、鉴权、路由 | `test_export_*`（9 个） |
| 修改后查询与导出反映变化 | `test_edits_*`（4 个） |

前端行为（防抖期间切换条件、请求竞态、加载失败、窄屏）没有自动化测试，在真实浏览器里逐项走查，结果记录在 `SUBMISSION.md`。
