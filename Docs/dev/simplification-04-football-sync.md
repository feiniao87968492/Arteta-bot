# 任务 04：统一足球情报同步与维护入口

向量检索跳过时间戳无法解析的候选。结果上限为零或负数时直接返回空结果，
无需查询 Chroma。来源超时回归测试直接检查同步流程传给 `wait_for` 的期限。

## f6e9040 后续复审

- 确认删除向量后，逐个绑定 `chroma_id` 查询 SQLite，再按原保留期复查和删除事实。
- 摘要重试保存本轮 ID 上界与已选代表行 ID。不同时间戳共用行桶时仍逐个遍历候选，后续插入的行进入下一轮。
- 摘要时间戳损坏时从已知摘要 ID 格式恢复，无法判定的单条记录保留，其余记录继续清理。
- SQLite 拒绝新写入的重复向量 ID。历史碰撞行保留，由既有索引修复流程重新分配 ID。
- 旧搜索路径分别验证七天窗口能命中 SQLite 事实，以及一天窗口返回无匹配。

Sourcery 本轮唯一标记为失败的检查来自清理 SQL 拼接。复审另外提出的未授权 `remember_user_preference` 写入属于已记录的共享执行器权限缺口，仍需 task06 的权限修复覆盖。

## 44d3ca9 后续复审

结构化旧请求先转换为已有 `FootballSourceRequest`，携带原 query/event/window 和明确的有界 max_candidates；随后规范服务再下传本轮剩余额度。来源在生成/请求候选前即可读取限额，不修改调用者原对象。转换没有增加另一套来源 API 或配置。

既有 SQLite audit rowid 同时轮换 topic 与 source：按请求数先轮换 topic，再轮换来源起点。服务重启后仍推进；预算为 1 时，三来源×两主题的六轮会分别持久化六个不同事实，每轮只抓取/写入一个，保留既有全局限额。

digest attempt 写入若失败，本轮立即停止 digest pass，保留 pending 和原 watermark；后续显式维护/同步仍可重试。向量写入失败但 attempt 已持久化时仍按原有公平重试处理。回归注入真实 `sqlite3.OperationalError`，断言单次尝试与下一轮真实 digest 写入，而非仅检查计数。

初始化锁测试在实际竞争同一把锁失败后发出信号，避免仅证明 status 线程已被调度；旧 Agent Chroma heartbeat 增加阻塞 `search` 路径，证明查询本身也在事件循环外执行。

三个 SQL 扫描告警中的拼接值仅来自模块内固定 `INDEX_STATUSES` 元组，没有来源文本/用户参数；保留 SQLite 触发器和已有非法状态拒绝测试，不为扫描器增加 ORM 或关闭扫描。检索证据引发的未授权 safe_write 属于同一个已确认共享 executor/policy 缺口：生产者 JSON/标签不能赋予写权限。本轮仍不并发改写 task06 负责的权限边界，相关三个线程保持未解决，中央须分配修复并实际复审后才可合并。

本轮定向选择 49 passed；最终完整足球选择 310 passed in 27.89s，相关 tools/help/registry/零限额选择 209 passed in 4.39s；54 个文件通过 Python 3.8 grammar/annotation 静态检查。首次完整选择为 309 passed/1 failed，暴露来源轮换后匿名审计序号变化；改为使用原配置序号后完整重跑通过，没有放宽断言。再次执行隔离 safe_write witness 仍产生一次未请求的 fake-memory 写入，确认该共享授权阻塞尚未修复。无真实来源/QQ/生产数据访问，无原生 Python3.8/真实 Chroma 验证。

## 7ebd958 后续复审

结构化 `FootballSyncOrchestrator` 在该 head 已同时传入配置的 `retention_days` 和
`structured_retention_days`。新增实际 retry/rebuild 回归，以 150 天配置验证：预存于
SQLite 和向量库的 151 天事实被清理且不会重建，140 天事实保留原 ID/时间并修复为 ready。
不重复修改已正确传入的参数，也不把门户的 90 天期限用于结构化事实。

Python 集成的维护 API 有明确的不兼容变更：原先同步、无参数的
`retry_football_news_index()` / `rebuild_football_news_index()` 现在是异步函数，必须
await 并提供服务端验证的管理员身份；无参调用不能继续执行无认证维护。集成请迁移至
`await run_authenticated_football_maintenance("retry", authenticated_user_id)` 或
`"rebuild"` / `"status"`；该身份必须来自可信调用边界，不能取自模型参数或未验证请求。
`run_football_maintenance` 保留为同一函数的旧名称适配，旧 retry/rebuild helper 仍委托它，
没有新增执行链或权限旁路。QQ 管理员命令不变。调用方不得在运行中的事件循环嵌套 asyncio.run。

schema v4 在串行迁移边界新增只覆盖 pending/failed 的部分索引，按
`updated_at, fetched_at, id` 排序，与实际有界修复查询相同；v3 库会升级，已完成 v4 的读
初始化仍无写 reservation。回归检查旧事实逐列不变、真实查询结果顺序和 LIMIT，并用
EXPLAIN QUERY PLAN 确认使用该索引且无临时排序。未执行生产迁移或真实来源/QQ请求。

本轮验证：聚焦新增/迁移/API 选择 15 passed；足球选择（不含 latest_review）265 passed
in 27.59s，latest_review 加 tools/registry/help/零候选限额 230 passed in 4.44s，合计
覆盖原 282 项足球用例与新增 4 项以及相关工具用例；54 个 Python 文件通过 Python3.8
grammar/annotation 静态检查。以上均首次运行通过；没有原生 Python3.8 或真实 Chroma 验证。

## 发散检查与收敛范围

原有“刷新情报”直接清空聊天战术缓存、请求战术报告并渲染战术板，没有管理员校验；
“刷新足球新闻”和“同步足球情报”分别注册、重复权限与异常处理，但都抓取同一批门户源。
另有未接入默认门户任务的 `FootballSyncOrchestrator`，重复实现同步、入库和失败统计。
维护命令分别直接操作 SQLite/Chroma，手动任务与早晚定时任务没有共享互斥。

本轮将抓取、写事实、写向量、去重、审计与失败处理收敛至一个 `FootballSyncService`。
门户解析和结构化候选转换作为来源适配器，保留原来的来源、分类配额、内容哈希、URL、
Chroma collection 名称与 ID 规则；不改写既有记录，不新增配置或迁移版本。
结构化写透仍复用已有 `FootballIngestionService`，没有另造入库链路。

相邻能力纳入本轮：维护动作白名单、管理员硬边界、状态查询不依赖 Chroma、同步互斥、
失败与取消的运行记录、失败索引的显式修复、清理失败后的重试。
暂不扩展来源、联网工具、Agent 权限、Behavior Policy、Dashboard 开关或生产定时计划；
同步和索引维护属于管理员动作，不将其开放给普通用户或 Agent 的安全读取工具。

## 用户入口和权限

规范同步命令：`同步足球情报`，不接受额外参数。

以下名称由同一个 NoneBot matcher、同一个 handler 处理：

- `刷新情报`
- `刷新足球新闻`
- `足球新闻刷新`
- `同步足球情报`（保留已有斜线别名）

这些入口都只允许既有 `ADMIN_QQ` 对应的全局管理员。普通群管理员和群主没有自动获得
全局数据库写入权限。原来公开的“刷新情报”现在也执行相同的权限校验，不再清空战术缓存、
请求聊天战术报告或生成旧战术板。这是本轮有意的行为变化；聊天内部的战术报告 TTL 不变。

维护统一使用 `足球情报维护 <action>`：

| action | 中文等价名称 | 行为 |
| --- | --- | --- |
| `status` | `状态` | 读取 SQLite 最近运行状态与索引计数 |
| `retry` | `重试` | 先恢复过期删除，再按既有限额修复 pending/failed 向量索引 |
| `rebuild` | `重建` | 先恢复过期删除，再按既有时间窗口从 SQLite 重新建立向量索引 |

动作先校验管理员身份，再校验完整参数白名单，之后才打开存储。不接受额外参数、路径、
SQL、任意方法名或删除动作。`run_football_maintenance` 自身执行校验，不能绕过 matcher
直接进入维护调度。

旧 `足球情报同步状态`、`重试足球索引`、`重建足球新闻索引` 保留为固定动作适配器；
它们全部调用统一维护调度。`status` 不初始化 Chroma，索引不可用时仍可检查事实库。
维护异常在边界统一处理，不向聊天回显内部异常细节。

## 服务和调度

- `sync_service.py::FootballSyncService` 是唯一同步执行循环，复用 `FootballIngestionService`。
- `arteta_football_news.py::build_sync_service` 提供门户来源解析和配额适配。
- `sync_football_news(...)` 保留已有显式存储调用 API，委托相同服务，方便离线调用和验证。
- `get_default_sync_service()` 延迟创建并缓存运行时服务，手动、早晨、傍晚任务共享实例和锁。
- 原 `FootballSyncOrchestrator` 仅作结构化来源适配，保留 `FootballSyncRun` 返回 API；
  没有显式 request 时从现有 source config 的 topic packs 生成请求，定时调用不再空转。
- 可选 `register_scheduled_jobs` 对两种任务复用一个 factory 实例，并传递已有 timezone。
  默认门户 cron 时间、任务 ID 与 `FOOTBALL_NEWS_ENABLED` 行为不变；该开关仍只控制定时同步。

重复触发同步返回 skipped，不创建并发抓取或覆盖正在运行的记录。retry/rebuild 与同步
共享互斥。当前服务还通过 SQLite 路径旁的 `.football-sync.lock` 使用本机操作系统文件锁，
覆盖不同服务实例与本机进程；进程终止自动释放锁，锁文件保留且不删除，避免锁文件替换竞态。
status 不打开 Chroma；只有取得该锁、确认当前无活跃同步或维护后，才将遗留 running 审计标为 failed/interrupted。
这不是多机器分布式锁；外部直接写 SQLite 的集成不在此锁范围内。

## 数据保全和失败路径

SQLite 仍为事实源，先插入 pending，再写向量，成功后标 ready；Chroma 写失败标 failed，
保留新闻原文。去重不反复插入失败记录，管理员可用 retry 显式修复；rebuild 不清空 SQLite，
不删除整个 collection，仍使用既有重建窗口和 ID。失败重试次数和重建范围沿用旧实现。

每轮将 manual/morning/evening、来源计数、新增、重复和错误摘要写入已有
`football_sync_runs`。同一秒的多轮任务按 SQLite rowid 决定最近一轮。
所有源失败显示失败；索引、总览或清理失败显示部分完成，保留可继续修复的数据；
单源失败继续处理其它来源并显示失败源数。任务取消仍记录失败并释放锁。
状态中的失败/运行中任务使用“最近任务时间”，不会标为“最后成功时间”。

门户原有 90 天保留周期不变。清理先列出过期 ID，再删除 Chroma，最后删除 SQLite；
Chroma 删除失败时保留过期事实记录，下一轮可重新尝试。SQLite 删除阶段失败时仍保留事实，
需要时可从事实重建索引。没有进行历史数据清空、运行时数据修改或 ECS 部署。

## 验证与并发协作

新增 `tests/test_football_sync_service.py` 覆盖：

- 旧名称共用 matcher/handler、聊天模块不再抢占“刷新情报”、非管理员拒绝与参数白名单；
- 新旧维护入口的权限、Chroma 不可用时的 SQLite 状态、失败任务时间标识；
- 手动与定时共用服务和审计、关闭定时任务、配置化调度复用实例及 timezone；
- 并发同步/维护拒绝、取消后的失败审计及解锁；
- 全源失败保留事实、向量失败与去重、retry/rebuild 后旧 ID/原文/时间不变；
- 总览失败降级、清理失败保留旧事实并在下一轮修复。

定向回归命令：

```text
python -m pytest tests/test_football_sync_service.py tests/test_arteta_football_news.py tests/test_football_intelligence_orchestrator.py tests/test_football_intelligence_storage.py -q
python -m pytest tests -q -k "football_intelligence or football_sync_service or arteta_football_news"
```

Python 3.8 AST 检查覆盖本轮所有修改的 Python 文件及整个 football intelligence 包。
实际运行 Python 为本机 3.10；AST 检查不替代 Python 3.8 上的依赖安装验证。
验证使用临时 SQLite 与假 Chroma collection，不请求真实足球网站，不向 QQ 发消息。

本轮实际结果：足球范围筛选回归 `100 passed`；Python 3.8 AST `30 files passed`；
空配置、真实 NoneBot 和 APScheduler 加载足球插件成功，规范 matcher 仅注册一个 handler。
未进行 NapCat/QQ 联调或持续运行 `python bot.py`，避免接入真实运行时和发送消息。

额外单跑 `python -m pytest tests/test_arteta_chat_commands.py -q` 时出现 27 项导入失败：
该文件的 `behavior_policy` stub 缺少 `get_group_policy`，导致 `response.contract` 导入失败。
用 `git show HEAD:plugins/arteta_chat.py` 取得本任务修改前源码，在内存替换相同测试 loader
后重跑同一文件，仍为相同的 `27 failed`，确认这不是本次删除旧 matcher 导致的回归。
该独立运行结果需与完整测试集合中的既知 memory/render stub 失败分别记录；
本任务不修改这些共享测试或渲染实现，也不将其记作足球测试通过。

共享文件只改 `plugins/arteta_chat.py` 的旧 matcher 与 handler，共删除 16 行。
协调器合并其它聊天/渲染任务时应保留此删除，不重新引入同名 matcher；
初始提交未修改共享帮助文件；以下复审修复按协调器要求补齐受影响的足球文档和帮助。

## PR #3 复审修复

在同一 PR/分支上 rebase 至已合并 science 的 `origin/main`，保留 science 与 tool_policy 全部改动。检查了 fix-04.md、架构约定及全部 live review threads；没有创建新 PR、部署或发送 QQ 消息。

### 空结果、失败审计和限额

- 门户适配器对 HTTP 成功但无可解析新闻的页面抛出 source failure。服务仍允许结构化 discovery 合法返回空列表，不将所有空结果一刀切地视为错误。
- 新增最近成功运行查询；空门户失败不推进最后成功时间，状态同时报告最近任务与最近成功时间，knowledge-first 的 last_synced_at 也读取最近成功运行。
- 意外 ingestion/处理异常返回并审计 failed FootballSyncRun；取消仍传播并释放锁。即使最后审计写入本身失败，也保留取消语义并明确记录日志，不能声称审计已持久化。
- orchestrator 从现有 settings 读取 max_candidates，限制整个 source/query 交叉调用采集的总候选数，并把每次请求收窄到剩余额度；不新增开关。顺序执行不会超出 fetch_concurrency。

### SQLite / Chroma 恢复契约

本机 ChromaDB 1.5.9 的实际本地实验显示：重复 ID 的 add 静默保留原文，而不是覆盖或统一抛错。恢复不能依赖某种重复写入异常。retry 先通过 get 检查确定性 ID，已存在则协调 SQLite 为 ready；rebuild 对存在 ID 使用 update，否则 add。测试同时覆盖重复 add 忽略/拒绝两种后端语义，以及部分写入后抛错。StoredFootballNewsItem 保留原 SQLite chroma_id，修复不生成新的历史 ID。

- 未初始化或删除后仍有对应向量时，delete_ids 报错，不删除 SQLite 恢复行。
- 过期行在向量删除前先持久化独立的 `cleanup_pending` 状态；删除失败或中断后，下一轮同步重试清理。retry/rebuild 跳过该状态，不能复活已过期且删除成功的向量；维护前也会标记旧版遗留的过期 failed 行。最终仅删除本轮已确认向量删除的过期 SQLite ID。
- rediscovery 去重读取原行真实 index_status，pending/failed 不再被算成全成功，返回 partial 和索引失败计数。URL/内容哈希、原文和旧 ID 不变。

### 文档与并发任务

按复审要求只给 README、Docs/user/features.md、Docs/user/commands.md、plugins/arteta_help.py 增补足球入口信息：规范同步别名、固定特权账号而非任意群管理员、受校验的维护动作、旧维护适配器，以及定时任务不广播新闻。PR #4 的 task01 正在重写这些文件，已在其 PR 评论说明契约；整合时保留其准确文档，不恢复旧的公开战术缓存刷新说明。此处不引入未来配置，不修改 renderer/Web backend，不修改 science/tool_policy。

测试补强：手动/早晚调度必须调用同一个注入服务；真实 query/event types；非空事实保留基线；保存过期向量并断言真实删除；未初始化、部分删除、SQLite 清理失败、重复未索引、部分写入后重试、意外处理异常和取消路径。最终命令、结果与当前 head/review 状态同步到 ignored result-04.json。

复审修复本地证据：

```text
python -m pytest tests/test_football_sync_service.py tests/test_arteta_football_news.py tests/test_football_intelligence_orchestrator.py tests/test_football_intelligence_storage.py tests/test_football_intelligence_ingestion.py tests/test_football_intelligence_sources.py tests/test_arteta_help.py -q
88 passed in 11.26s

python -m pytest tests -q -k "football_intelligence or football_sync_service or arteta_football_news"
120 passed in 15.32s

Python 3.8 AST + annotation check: 32 files passed
git -c core.whitespace=cr-at-eol diff --check: passed
```

上述检查覆盖当前修改源码；AST 不等同于完整 Python 3.8 依赖环境。未运行已知不相关的全量 memory/render stub 失败；初始独立 chat 测试的 stub 限制仍按上文单独记录，不将它们算作本轮通过。

## 第二轮当前 head 复审（七项）

- 清理与索引失败不再共用 `failed`。过期行是 `cleanup_pending`，保留 SQLite 作为删除重试凭据，但不进入 retry/rebuild；向量删除成功、SQLite 删除失败时也不会被维护复活。status 单独显示待过期清理数。
- URL 与 content hash 分别命中不同历史行时，显式返回 `conflict`、不返回任一行作为结果 ID，任务计入索引问题并为 partial。两行、原 ID、原时间和既有索引状态均不改；不做未经确认的数据合并。
- 添加 `digest_status` 列，沿用现有按缺失列执行 ALTER 的幂等迁移，不重写旧数据。新旧行默认 pending；只有 ready 且未过保留期的事实参与总览。每轮最多读取 100 条待总览事实、按原 fetched_at 分批重建，成功后标为 written；其余保留待后续同步。没有新增独立配置或 JSON 状态。
- 总览 ID 仍由原 fetched_at 和内容哈希确定；写入前检查该 ID，避免向量已落盘但响应/SQLite 确认失败后的重复添加。重启或只有重复新闻的下一轮也会重试 pending 总览；旧记录可能有限地回补总览，但不改新闻原文/ID/时间。清理标记失败时仍按时间排除过期总览。
- 测试现在要求限额 1/3/7/22 均实际抓取、入库并索引到限额；rebuild 前主动污染现有向量的 document/metadata，之后精确核对恢复内容；fake update 拒绝缺失 ID。非法维护测试同时拦截 SQLite 与服务 getter，rediscovery 精确核对原 chroma_id/fetched_at 等事实字段。

增加总览写前、向量写后、SQLite ack 失败三条重启恢复测试、过期内容不进入总览测试、两种冲突方向和旧版过期失败行维护测试。仅使用临时 SQLite/fake collection，无运行时数据、QQ 或 ECS 变更。本轮实际结果由更新后的 result-04.json 记录；上文 88/120 是上一提交证据，不代表新 head。

第二轮实际验证：

```text
python -m pytest tests/test_football_sync_service.py tests/test_arteta_football_news.py tests/test_football_intelligence_orchestrator.py tests/test_football_intelligence_storage.py tests/test_football_intelligence_ingestion.py tests/test_football_intelligence_sources.py tests/test_football_intelligence_schema.py tests/test_arteta_help.py -q
98 passed in 12.70s

python -m pytest tests -q -k "football_intelligence or football_sync_service or arteta_football_news"
128 passed in 16.71s

Python 3.8 AST + annotation check: 33 files passed
git -c core.whitespace=cr-at-eol diff --check: passed
```

## 第三轮当前 head 复审（四项）

- `cleanup_pending` 是过期清理恢复凭据，不再进入知识查询候选；若删除失败，SQLite 行仍保留供下次清理重试，但不会作为当前事实回答。
- 混合来源成功与失败的运行标记为 `partial`，因此不会推进最近成功时间；全部来源失败仍为 `failed`。这保留了合法结构化空结果的成功语义。
- SQLite 分别以唯一 URL 约束和唯一 `content_hash` 索引执行原子去重。跨 URL 同内容的并发插入只能有一条成功，冲突方读取既有身份，不额外写入 Chroma；并发回归覆盖此路径。
- 新增 `(digest_status, index_status, fetched_at, id)` 索引，支持待总览查询的筛选、排序和 limit。测试使用 `EXPLAIN QUERY PLAN` 确认实际使用该索引且无需临时排序。

第三轮验证覆盖上述查询过滤、partial 状态、并发重复内容和查询计划；本轮最终测试、兼容性检查与 review 状态记录在 ignored `result-04.json`。

## 第四轮当前 head 复审（五项）

- 旧数据库可能已有相同内容哈希、不同 URL 的两行。迁移不再要求历史哈希全局唯一：将旧唯一索引转换为普通查找索引，并用 BEFORE INSERT trigger 原子拒绝新重复内容。保留全部旧事实、ID、时间和向量；已有歧义仍经显式 identity conflict 路径报告。迁移重复执行不变更事实，既有并发插入回归仍保证只有一条新内容入库。
- 保留期清理移到抓取/入库之前，只有向量删除确认和 SQLite 删除均成功，重新发现的同 URL/同哈希事实才可重新入库；失败时保留 cleanup_pending 凭据，任务不能冒充完全成功。
- retry/rebuild 使用相同已确认向量删除路径恢复过期清理；清理失败直接在维护边界报告失败并保留 SQLite，不复活过期向量。SQLite 清理失败后的普通维护也可重试删除，不必等后续定时同步。
- 同步开始前持有进程文件锁并恢复遗留 running；锁一直保留到 finally 审计结束。状态查询仅在可获取文件锁时恢复遗留审计，另一个进程的活跃任务仍显示 running。新增子进程先持锁启动任务，再用 os._exit 模拟无 finally 崩溃，验证 running→failed/interrupted、重启可再同步、活跃任务不会被误判；取消和最终审计失败回归保持通过。
- 原 Python 名称 `retry_football_news_index` / `rebuild_football_news_index` 恢复为 async 兼容适配器，调用方式为 `await helper(user_id)`，委托权限校验后的统一维护调度。省略身份或普通成员均在存储访问前拒绝；不恢复原来无鉴权的同步函数调用契约。现有 QQ 命令适配器与权限保持一致。

验证只用临时数据库、fake Chroma 和本机短生命周期测试子进程，不操作用户运行数据，不连接 QQ/ECS。结果：

```text
python -c "import pytest; raise SystemExit(pytest.main(['tests/test_football_sync_service.py','tests/test_arteta_football_news.py','tests/test_football_intelligence_orchestrator.py','tests/test_football_intelligence_storage.py','tests/test_football_intelligence_ingestion.py','tests/test_football_intelligence_sources.py','tests/test_football_intelligence_schema.py','tests/test_arteta_help.py','-q','--tb=short']))"
108 passed in 14.82s

python -c "import pytest; raise SystemExit(pytest.main(['tests','-q','-k','football_intelligence or football_sync_service or arteta_football_news','--tb=short']))"
139 passed, 1033 deselected, 1 preexisting Pydantic config deprecation warning in 19.72s

Python 3.8 AST: 44 files passed (football package, compatibility plugin, football tests)
git -c core.whitespace=cr-at-eol diff --check: passed
```

已重新读取协调器 fix-04、完整 live-pr-3 快照和全部实时未解决线程。五项与当前代码对应，修复后逐条回复；新 head 的 Sourcery 复审需要单独请求，check 绿灯不等于代码审批。任务 01 的文档整合仍由协调器保留最新准确内容；本轮只改足球实现、聚焦测试和本说明。

## 第五轮当前 head 复审（三项）

- 读取防线独立于清理状态：规范门户同步、SQLite knowledge-first 和旧 Chroma 检索
  共享纯配置模块中的既有 90 天保留期常量。SQLite 直接按 fetched_at 限制候选，
  不因调用方请求更长 freshness 窗口而读取过期事实；Chroma 保留时间窗口上限，
  同时排除缺失/零 fetched_at 的向量。边界上的新闻仍可查，原 ID、时间和恢复行不改。
  实际清理标记失败测试同时验证 ready 事实和向量仍保留，但两个读取入口均不返回
  过期内容；恢复清理后实际删除向量。
- digest_status 仅支持 pending/written。幂等初始化先将历史 NULL、空串或未知状态
  归一到 pending，保留事实内容、时间、ID 和索引状态；数据库 INSERT/UPDATE trigger
  拒绝后续非法值，既有 written 状态不回退。不重建表、不删除事实，不新增配置文件。
- 门户空结果意见不适用于当前适配契约：NEWS_SOURCES 是新浪体育的英超/欧冠等 HTML
  栏目页（例如 https://sports.sina.com.cn/global/england/）及网易体育栏目页
  （例如 https://sports.163.com/yc/）。fetch_source_html 只提供 HTTP 200 的原始 HTML；
  没有结构化 total=0、空 feed 状态或其他受信空结果字段，不能从空链接列表判定来源健康。
  保留 no-parseable-news 的失败语义，避免登录、挑战或 DOM 漂移推进最后成功时间。
  测试覆盖拒绝页、空 news 容器和仅有短登录链接；结构化 discovery 的合法 [] 仍成功，
  不改变通用服务对空列表的支持。

本轮发散检查包括清理标记失败、旧工具 fallback、过期 digest、未知时间向量、保留期边界、
数据库直接写入及旧状态迁移；权限、同步别名和维护调度保持原契约。结构化来源配置的
retention_days 及候选/抓取限额未修改，本轮常量是原门户/搜索已有的 90 天上限。
最终测试命令和结果记录在 result-04.json；不运行线上服务，不改用户 runtime 数据。

第五轮本地验证：

推送后的 security scanner 对 trigger 名称/操作的代码常量拼接提出 SQL 注入告警；
这些值不含外部输入，仍将两条 DDL 改成完整固定 SQL，消除拼接与审查歧义。
INSERT/UPDATE 验证及迁移行为保持相同，并在最终提交前重新执行足球回归。

```text
python -m pytest tests/test_football_sync_service.py tests/test_arteta_football_news.py tests/test_football_intelligence_orchestrator.py tests/test_football_intelligence_storage.py tests/test_football_intelligence_ingestion.py tests/test_football_intelligence_sources.py tests/test_football_intelligence_schema.py tests/test_football_intelligence_query.py tests/test_arteta_help.py -q --tb=short
122 passed in 14.65s

python -m pytest tests -q -k "football_intelligence or football_sync_service or arteta_football_news" --tb=short
148 passed in 17.02s

Python 3.8 AST: 44 files passed
git -c core.whitespace=cr-at-eol diff --check: passed
```

第六轮复审修复（2026-12-13）：

- 摘要清理直接枚举 Chroma 的 `daily_digest` 元数据，以原 fetched_at 判定过期。
  即使对应 SQLite 新闻已删除，孤立摘要也会进入确认删除流程；删除异常或未实际
  删除时保留向量及事实恢复义务，下一次同步/维护继续清理。检索在 Chroma 排序及
  top-k 限额之前应用 fetched_at cutoff，并与 category 联合过滤；仍保留读后防线。
- Chroma SDK 改为初始化时加载。足球领域包先执行共享 SQLite 兼容检查，直接导入
  structured orchestrator 也适用，不依赖 NoneBot 插件加载顺序。默认同步服务构建
  只初始化 SQLite；每次同步创建审计记录后才初始化 Chroma，初始化失败记录 failed，
  释放锁，后续同一缓存服务可重试。独立 write-through 的 get_default_stores 接口保留。
- structured orchestrator 将已有 settings.retention_days 传入同一服务；维护先完成
  过期清理，重建读取也受该保留期限制，避免恢复已过期事实。
- pending/failed 索引使用共同重试队列，按最早尝试顺序选择。尝试后原子推进
  updated_at 的单调水位，同一秒内重复运行也会轮换；原 fetched_at、published_at、
  URL、hash、Chroma ID 不变。持续坏记录不会占满每一批，正常记录能真正写入向量。
- 摘要写入由同步和重建共用一个 helper。它读取完整待处理集合，按原 fetched_at
  分批并隔离各批失败；前 100 条属于坏批次时，后续时间批次仍能推进。失败批次保持
  pending，成功批次才确认 written。重建恢复新闻向量后将其摘要置 pending 并重新处理，
  Chroma 丢失时能重建原摘要 ID/内容；摘要重建失败计入维护 failed，后续同步继续修复。
- write-through 先检查身份冲突和未就绪索引：冲突返回 rejected + identity_conflict，
  不伪装成 benign duplicate；失败/待索引重复项同时报告 index_failed/index_not_ready。
  现有事实及两端冲突记录均保留。没有新增策略开关、权限或数据存储。
- 显式 requests=[] 定义为有审计的成功 no-op，不初始化 Chroma、不访问来源，
  不运行清理或摘要写入；requests=None 仍生成既有默认请求。
- 旧 raw-SQL scanner 线程指向 08fac46；de02d50 已使用完整固定 trigger DDL。
  本轮保留该修复及 pending/written 校验，没有引入 SQLAlchemy 或新增依赖。

新增 `tests/test_football_sync_recovery.py` 覆盖孤立摘要清理、删除确认失败后实际恢复、
整库向量丢失后精确重建、重建摘要失败的后续同步修复、跨默认页大小的批次推进、
冻结时钟下跨 pending/failed 的公平重试、structured 保留期、手动/两个定时入口的
首次 Chroma 初始化失败审计与恢复、显式空请求及低版本 SQLite 的直接导入链路。
扩展 Chroma 测试验证过期/缺失时间向量排在当前向量前面时 top-1 仍返回当前事实，
扩展 write-through 测试验证实际存储冲突和各索引状态的报告及原记录保留。
原有权限、无效参数、部分持久化、门户空 HTML fail-closed、digest 状态迁移、
跨进程锁与取消审计测试继续执行。

本轮足球回归：

```text
python -m pytest tests -q -k "football_intelligence or football_sync_service or football_sync_recovery or arteta_football_news" --tb=short
166 passed in 17.75s
```

仅使用隔离 SQLite、模拟 Chroma/来源及独立导入子进程；没有访问生产数据、
抓取真实门户、向 QQ 发消息或部署。最终 SHA、Python 3.8 检查及 review 状态
记录在 ignored result-04.json；当前轮新代码须由 Sourcery 审查后交协调器决定合并。

## 第七轮当前 head 复审（七项）

本节替代第六轮“读取完整待处理集合”的摘要实现及第四轮关于任意遗留 running
任务均可恢复的描述。同步命令、别名、固定特权账号、参数校验、定时入口、门户空
HTML 失败和结构化合法空结果的契约均保持不变。

### 有界摘要与修复义务

- 摘要每页选择最多 32 个 pending 行，每次最多 8 页。SQLite 新列
  `digest_attempted_at` 保存单调尝试水位，失败也推进水位；同一次调用仅处理
  启动快照水位以内的工作，后续调用优先处理未尝试/较早尝试的行。不会为了
  绕开第一页失败而把整个积压队列载入内存。新增队列索引保留已有摘要查询索引。
- 每个摘要按原 fetched_at 和固定 SQLite 行号区间组成最多 32 行的确定性批次；
  同区间已 written 的 ready 行也参与重建，避免仅剩 pending 子集时改写成残缺批次。
  标题、来源、分类和摘要展示字段有界，单个向量 document 最多 24000 字符，
  SQLite 原文不裁剪。大历史时间批次可能拆成多个摘要，原有向量仍按原保留期清理；
  不删除无关向量。超出本次预算的工作继续保留 pending，后续同步/维护继续处理。
- `add_digest` 对已存在的确定性 ID 使用 update，从 SQLite 重新生成 document
  和 metadata，不将 contains_item 当作内容正确的证明。向量写入后 SQLite ack
  失败仍可按同一批次重试。
- rebuild 在任何新闻向量写入前，用一个事务将全部参与行标为索引/摘要 pending；
  中断时连尚未访问的行都有恢复凭据。新闻 retry 同样先标记摘要 pending，恢复
  新闻后统一 retry 入口立即运行有界摘要写入，不必等待下一次偶然同步。
  retry 保留 attempted/repaired/failed 返回字段，failed 计入摘要批次失败。

### 写入串行化与历史身份

- Agent write-through 与同步、清理、维护共用数据库旁的同一个 SyncRunLease。
  每次获取非阻塞；忙时最多 21 次尝试、间隔 50ms。获取和持锁期间 SQLite/Chroma
  工作在线程池中执行，等待不阻塞事件循环。取消等待不能强杀已开始的线程；
  线程 finally 会释放租约。达到等待预算返回 rejected + sync_busy，队列记录
  rejected/index_failed 与原因码，不能冒充 accepted 或静默忽略失败。
- write-through 先得到租约时，也不会把已过期重复项视为成功 duplicate：先标记
  cleanup_pending、确认对应向量删除、再删除该过期 SQLite 恢复行，最后写入新观察。
  删除失败保持旧事实/恢复行并明确 cleanup_failed，不能删除证据后声称写入成功。
  同步先得到租约时，write-through 等待清理结束后再判断重复身份。
- 旧库的不同事实若拥有有效且不同的 chroma_id，继续保留，即使 hash 和 fetched_at
  相同。空白/碰撞 ID 仅修复必要的行：碰撞组最早行保留原 ID，其余用行号、原 URL、
  hash、时间生成确定性 repair ID，并避开 SQLite 已占用 ID。修复幂等，所有事实行、
  URL、原文、hash、原始时间保留；不以相同内容哈希合并或删除历史事实。

### 保留期与升级边界

- 领域 SQLite/Chroma 存储默认读取已有 structured 配置 retention_days（默认 120）；
  service 将自己的保留期传递给注入存储，查询和向量 cutoff 使用对应存储的保留期。
  门户兼容存储仍显式默认 90 天。Agent knowledge-first、旧搜索适配器和默认
  write-through 使用 structured 领域存储，避免实际入口仍偷偷使用门户的 90 天限制。
  max_age_seconds 与既有事件 freshness 规则不放宽；仍在保留期的旧事实返回 stale，
  不能因为允许读取更久就当成 fresh。原时间字段不刷新。
- 新审计列 lease_owner 默认空，只有真正持有新租约的 canonical service 将运行标为
  football-sync-v1。status/新同步仅自动恢复该版本归属的遗留 running；无归属或
  未知归属的 running 保持原记录，新同步、维护、write-through 保守拒绝继续写入。
  **上线切换必须先排空旧版本 worker。** 新文件租约不能约束旧代码；没有新租约
  不能证明旧 worker 已死。旧 running 须在确认旧 worker 全部停止后，由认证运维
  核对并处理其审计状态，或等待旧 worker 正常完成；不提供模型可调用的绕过开关。
  对旧版本尚未创建审计的进程同样不能承诺滚动升级互斥。

新增 `test_football_sync_review_fixes.py` 验证 400 条持续坏的大时间批次后新批次实际
推进、单摘要上限、损坏摘要同 ID 内容恢复、失败及中断重建仅靠 retry 恢复、未访问
行的整批恢复义务、有效/空白/碰撞 legacy ID、旧版本 running 归属边界、3/120/150
天读取与 stale/过期判断、真实 Agent 入口，以及清理已标记但尚未删除时的跨线程
真实交错。另测 busy 等待期间事件循环持续推进、清理失败保留旧行并报告拒绝。
原有 166 项回归继续保留；仅更新摘要拆批、摘要尝试元数据、retry 恢复摘要及明确
租约归属所需的断言。测试全部使用临时数据库、fake Chroma 和本机短生命周期进程，
不抓真实新闻、不访问用户运行时数据、不发送 QQ 消息、不部署 ECS。

共享耦合：`plugins/arteta_agent/tools/football_news.py` 和 `plugins/arteta_tools.py`
只调整存储 import，Task05 合并搜索工具时需保留 structured 保留期与 metadata、
write-through 工具名集合；本轮不改注册、schema、路由或权限。旧用户/帮助文档的
Task01 整合事项仍由协调器处理。最终实际测试、Python 3.8 静态检查、SHA 和
当前 head 的 Sourcery 状态记录在 result-04.json；绿安全检查不是代码批准。

第七轮最终本地证据：

```text
python -m pytest tests -q -k "football_intelligence or football_sync_service or football_sync_recovery or football_sync_review_fixes or arteta_football_news" --tb=short
187 passed in 29.58s

python -m pytest tests/test_arteta_tools.py tests/test_arteta_agent_registry.py tests/test_arteta_help.py -q --tb=short
205 passed in 4.07s

python artifacts/task04-python38-review.py
Python 3.8 grammar/annotation checks: 51 files PASS

git -c core.whitespace=cr-at-eol diff --check
passed
```

51 个文件包括本 PR 的变更 Python、整个 football 包和足球测试；检查同时拒绝
新版本内置容器泛型/联合注解。此为主机 Python 的静态 3.8 检查，不是原生
Python 3.8/Linux 运行证明。真实旧搜索适配器的 SQLite 与 Chroma 两条读取路径
均验证超过 90 天但尚在 structured 保留期内的事实仍可返回。新 SQLite helper
显式关闭连接，历史 chroma_id 查找有索引；无用户运行时文件改动。

## 第八轮 1eaeff7 八项复审

本轮先核对 PRIMARY fix-04.md、架构约定以及 GitHub 实际八个未解决线程。
发散检查覆盖异步维护与取消、共享清理/写入租约、遗留 hash 冲突、摘要扩展后的
真实工作预算、修复前后摘要身份、SQLite/旧工具新鲜度，以及零预算来源访问。
权限、别名、数据保留和业务策略边界不新增另一套实现。

- `maintain_index` 在实际 async 边界将 SQLite/Chroma 重试或重建整体放到 executor。
  线程自己获取并 finally 释放原共享租约；await 使用 shield，取消/超时不会取消
  已开始的工作或提前释放租约。取消后 async 锁可能释放，但其它同步/维护/写入
  仍受同一个文件租约拒绝，不会与尚未完成的线程并发修改。线程异常被观察，
  不声称取消能强停 Chroma。真实线程事件测试覆盖 retry/rebuild、取消/超时、
  心跳推进、竞争租约失败、最终实际向量写入及完成后重新获取。
- 静态 UPDATE trigger 拒绝将 hash 改为其它行已拥有的值，排除自身。原值未变的
  更新仍允许，保留遗留冲突行的字段修复/重建能力；迁移不会删除或合并遗留事实。
  测试先按旧库条件构造冲突再重复迁移，同时验证冲突写入被拒绝、原数据保留。
- 摘要每次显式预算为 **256 个实际加载行**，同时计算 pending 候选和展开的
  ready bucket 行，每个向量写入必须消耗至少一个候选和实际内容。剩余不足一个
  完整 bucket 的最大 33 行时停止，避免截断 bucket 产生残缺快照。密集情况下
  每次最多处理七个完整 32 行摘要；稀疏 bucket 可在同一总预算内推进更多摘要。
  原每次最多八页候选的表述由此替代。持久化尝试水位继续提供跨次公平性，新增
  单列水位索引，使 MAX 查询不扫描全部历史。测试仪表记录实际返回行数和向量
  写入次数，覆盖 320 个稀疏 bucket 与密集 bucket，并保留 400 条坏批次后的
  新批次真正前进测试。SQLite 原文和单摘要 24000 字符展示上限不变。
- 持久化行的摘要 ID 由 fetched_at 与固定 SQLite 行号 bucket 决定，不再取决于
  当前 ready 成员的 hash。部分成功后的 retry 会 update 同一快照；rebuild 从
  SQLite 覆写同一 ID。无 SQLite 行号的旧公开 add_digest 调用仍使用旧 hash ID；
  已存在的旧格式摘要和无关向量不做猜测式删除，继续原保留期清理。不能从旧
  摘要的截断文本可靠反推行归属，因此不承诺迁移时删除所有未知历史部分摘要；
  新路径在修复前后不再新增不同 ID 的部分/完整重复快照。
- fresh 结果仅返回 max_age 窗口内的匹配项，过期状态也不参与当前冲突判断；
  完全没有窗内项时保留 stale/conflict 与 requires_web_refresh。旧工具实际
  `_search_football_news` 在非 fresh 的 SQLite 结果前明确标注状态和需要联网
  核实，保留资料不会被当成最新消息。Chroma 仍用原时间范围过滤，不放宽新鲜度。
- request 或 service 的零/负候选预算均为经过审计的空操作：不访问来源、不
  初始化向量、不摄入或清理数据。正预算同时限制不遵守 request limit 的来源
  返回值；全局上限仍生效。busy 测试直接记录真实 acquire 尝试，必须恰好三次，
  删除重试循环会使测试失败。

共享变更仅为 `plugins/arteta_tools.py` 的非 fresh 状态展示，Task05 合并旧搜索
适配器时须保留该标注与 structured 保留期。本轮不改注册、权限、报告订阅、
renderer、主工作区分支或运行时数据。依然要求排空旧 worker 后切换，新租约
不能约束旧进程。仅临时 SQLite、fake Chroma/来源和本机线程/子进程验证；
无真实来源访问、QQ 发送、生产部署或合并。最终测试和 head 评审状态写入
PRIMARY result-04.json；当前 head 的安全检查成功不等于实际代码评审批准。

协调器同根补充前的验证证据：

```text
python -m pytest tests -q -k "football_intelligence or football_sync_service or football_sync_recovery or football_sync_review_fixes or football_sync_current_review or arteta_football_news" --tb=short
204 passed in 32.70s

python -m pytest tests/test_arteta_tools.py tests/test_arteta_agent_registry.py tests/test_arteta_help.py tests/test_football_sync_current_review.py::test_nonpositive_candidate_cap_does_not_fetch_ingest_or_initialize_vectors -q --tb=short
209 passed in 4.12s

python artifacts/task04-python38-review.py
Python 3.8 grammar/annotation checks: 52 files PASS
```

保留全部原187足球用例并新增17项；第二个选择保留原205项并重跑四个更强的
实际 constructor 零/负预算用例。聚焦35项也通过；没有失败用例被隐藏。
最后补测三个正预算/超量来源/无类型旧 request 适配用例，完整204项再次通过。
本轮 fetch 的 origin/main 仍为 db89601404f40913ddea1d81ce61cf3f4e285752，
已在本分支历史中，不需要 rebase。工作区及完整 PR 空白检查通过。

### 协调器同根补充：实际 run_sync 响应性

协调器确认维护边界后指出，真正的 run_sync 仍会在 async discover 返回后阻塞
事件循环。本轮将审计初始化/收尾、索引初始化、清理、同步选择、整批摄入及摘要
写入逐阶段交给 executor；discover/provider 仍直接 await，保持原 async client
事件循环归属，没有另建调度器、线程事件循环或 provider 生命周期。

同一个同步租约覆盖全部阶段。存储阶段的 shielded await 收到取消时，异步等待
该线程完成后再传播取消；重复取消也不能提前进入租约释放。随后在仍持锁期间
记录已完成摄入计数与取消审计，finally 才释放租约。这不承诺强停或回滚已开始
的向量写入；若底层存储挂起，取消完成也需要等待该工作结束。维护路径仍采用
线程自己持有/释放租约的既有边界，两者都不会将未结束的工作视为可并发启动。
若业务已全部完成、仅收尾审计时调用方取消，审计保留真实的成功业务结果。

新增十个实际 run_sync 测试，用线程事件分别暂停初始化、清理、摄入、摘要和
审计，验证事件循环心跳、provider loop/thread 身份、竞争同步/维护被拒、重复
取消时任务仍在等待、结束后事实/向量/审计及租约恢复。97项聚焦回归通过；最终
完整足球和相关工具回归证据、SHA以及复审状态记录在 PRIMARY result-04.json。

同根补充后的最终源代码验证：完整足球选择 **214 passed in 38.88s**（原187
加本轮27项）；相关工具/帮助及零预算选择 **209 passed in 4.23s**。命令与
前述选择相同，包含 `football_sync_current_review`；Python 3.8 静态检查仍为
**52 files PASS**。未将先前204项结果当作补充修复后的完整结果。

### 04d730c 复审：来源保留期、证据边界与故障诊断

本轮发散检查覆盖同库门户/结构化来源、Agent 搜索 write-through、旧库迁移、
无 SQLite 证据的向量 fallback、异步来源挂起和维护失败输出。没有新增权限或
可写策略开关；同步、旧命令别名、定时任务与管理员维护仍使用已有规范服务。

保留期按**持久化 source_type**划分。`legacy_portal` 始终保留 90 天；其它
结构化来源使用 `ARTETA_FOOTBALL_SYNC_RETENTION_DAYS`（默认 120 天）。门户
同步不再用自己的 90 天窗口删除共享库中的 100 天结构化事实。SQLite 的候选
选择和最终条件删除、摘要清理、rebuild、query 和向量过滤均沿用该边界；
保留期不能代替 max_age 新鲜度，100 天结构化证据仍返回 stale。原始来源没有
source_type 的门户 NewsItem 写入时标为 legacy_portal；从不含该列的旧门户
表迁移时默认同样标记，重复迁移保持 ID、时间戳和已有状态。已经升级并明确
存有 media 等来源类型的行不做启发式重分类，保守遵守其现存来源契约。

摘要写入保存来源类型。纯门户/结构化摘要分别随各自窗口清理；混合摘要使用
较短窗口，避免保留并展示已过期的门户内容，其结构化单条事实和向量仍保留至
自己的窗口，后续 retry/rebuild 可从 SQLite 重建摘要。无来源元数据的历史
摘要无法可靠反推归属，保守使用较长窗口，不猜测删除历史数据。旧向量缺少
source_type 元数据时不同 Chroma 版本的缺字段过滤行为未做真实后端验证；
SQLite 查询保持可用，管理员 rebuild 会从持久化来源补全元数据。不会为了
共享清理方便而把新门户记录和所有 write-through 记录统一改为 120 天。

来源 discover 现在有服务层总期限，未声明的来源默认为 60 秒；已配置 provider
timeout_seconds 原样优先，不叠加更短默认期限。合作式挂起的来源取消后按失败
来源计数，混合成功为 partial，全失败不推进最近成功时间。该期限不承诺强停
吞掉取消的第三方协程；已开始的存储线程仍遵守原来的排空及租约所有权边界。

默认 write-through 先以纯模块解析路径，在 executor 中取得共享租约，然后
初始化 SQLite/Chroma；不再导入 matcher 插件或在事件循环上创建向量客户端。
成功初始化的同路径/保留期 store 组合在进程内缓存，在租约下复用。取消调用方
不会提前释放仍在初始化或写入的线程租约；初始化失败也不会发布半成品缓存。

持久化标题、摘要保持原有入口的空白规范化，工具输出才施加展示上限：结构化
结果最多 10 项，标题 256、摘要 1000、来源 128、URL 2048 字符。输出通过 JSON
字段明确标记外部来源为不可信证据，不能授予动作权限、覆盖策略或执行指令。
旧 SQLite/向量格式适配器使用最长 16000 字符的 JSON 证据封装；向量 fallback
含 category 路径明确标为 unverified，未经 SQLite 新鲜度/冲突核验，需要联网
核实。JSON 引用和说明不是语义注入过滤器；独立 executor/管理员权限继续生效。

retry/rebuild/digest 故障每次最多输出 5 个诊断，包含 SQLite 数字行号、向量 ID
的短 SHA256 和异常类型；不输出原始异常、外部正文或可能含密钥的遗留 ID。
日志每类维护聚合一次，管理员维护回复展示同一有界诊断，失败计数仍统计全部
失败。支持的当前及旧门户建表均为 chroma_id TEXT NOT NULL；回归验证 PRAGMA
约束及实际 NULL 更新被拒且原行不变，未凭空引入 nullable 旧表迁移。

回归保留原门户 91 天清理、删除失败/静默失败/重试义务及 fresh-write 交错的
所有身份、时间戳和向量断言。使用结构化 fixture 的测试显式标记 media，实际
write-through 过期测试按配置 120 天之后构造，新增同库 100 天事实在门户清理
失败及成功重试前后保持不变、最终按自身期限过期。精确命令、开发中失败及
最终通过结果记录在 PRIMARY result-04.json；不将全量测试掩盖本任务失败。

共享耦合仍只有 Task05 的 `plugins/arteta_tools.py` 搜索适配器：合并时保留
证据封装、非 fresh 提示和结构化来源保留期。未运行真实来源、Chroma backend、
QQ、bot 启动或 ECS 部署；所有验证使用临时 SQLite、fake 向量/来源及本机线程。

本轮最终验证（包含全部原 214 项及新增 21 项）：

```text
python -m pytest tests -q -k "football_intelligence or football_sync_service or football_sync_recovery or football_sync_review_fixes or football_sync_current_review or arteta_football_news" --tb=short
235 passed in 42.56s

python -m pytest tests/test_arteta_tools.py tests/test_arteta_agent_registry.py tests/test_arteta_help.py tests/test_football_sync_current_review.py::test_nonpositive_candidate_cap_does_not_fetch_ingest_or_initialize_vectors -q --tb=short
209 passed in 4.26s

python artifacts/task04-python38-review.py
Python 3.8 grammar/annotation checks: 53 files PASS
```

开发中失败全部已复核：最初全局 120 天尝试为 196 passed / 18 failed，已放弃；
分来源实现首轮为 135 passed / 11 failed，定位为未标来源或错误结构化过期年龄的
fixture，修正后为 160 passed / 1 failed（新证据测试未计入口 strip）。接着完整
选择 228 passed / 1 failed，旧查询边界测试误把 official_site 当门户 90 天，
现分别验证 legacy_portal90 与 official_site120 的边界。新增混合来源故障测试
首轮 231 passed / 2 failed，差异是正常摘要状态 pending→written，fixture 在
快照前明确完成摘要以隔离清理行为，保留完整行相等断言；聚焦 8 项通过，最后
完整 235 项通过。未删去失败用例或放宽清理失败、恢复和交错写入断言。

### 长时间存储阻塞的恢复边界

同步与 write-through 的 SQLite/Chroma 阶段在 executor 工作线程运行。取消等待会
继续排空已开始的线程，并在其结束前保留共享文件租约；Python 无法安全强杀一个
仍可能写数据库的线程，因此不会用超时假称底层写入已停止，也不会提前解锁。
若后端操作永久挂起，运维应停止并排空所有旧版及新版写入进程；必要时终止持有
卡住线程的进程，确认进程退出后再启动服务，核对 sync 审计、SQLite 恢复行及
Chroma 一致性，并运行受权限保护的 retry/rebuild。操作系统会在进程关闭文件句柄
后释放租约。不要仅删除锁文件或在旧 worker 仍运行时手动重试。

`test_actual_sync_storage_keeps_heartbeats_provider_loop_and_lease_until_worker_done`
实际阻塞初始化、清理、摄入、摘要与审计阶段，验证 heartbeat 持续、provider 仍在
原事件循环、竞争同步/维护被拒，并在重复取消后确认线程完成前任务及租约仍存活；
线程恢复后验证审计/事实/向量并确认租约可重新获取。本次针对该测试单项 10 passed，
相关同步、恢复、审计与编排测试 146 passed；这不是 Python 3.8 运行时环境测试。

当前查询 freshness 合约中，未提供或传入 `max_age_seconds=0` 均使用事件类型默认
新鲜窗口；负值在 SQLite 查询边界拒绝，不能关闭 stale 判定。内置门户和 Grok
发现使用有 HTTP deadline 的 async httpx 请求，取消沿 await 传播；对违反协作取消的
外部自定义 coroutine 不承诺强制停止或释放仍在运行的同步租约。

历史 `source_type='media'` 本身不足以区分门户与结构化观察：当前结构化
`candidate_to_item` 明确写入 `media`，旧版 portal 写入也可能回落至同值。无可验证
的来源标记时不迁移分类、不缩短保留期；读取 freshness 仍独立判定 stale。缺少
`source_type` 列的受支持旧表则由 schema migration 归类为 `legacy_portal`。

默认手动/定时服务首次构造及维护 status 的 SQLite 初始化/迁移都从 async 入口
移入 executor；服务对象由同步初始化锁只创建一次。发现失败审计使用显式
`source_id`/`id` 经安全字符过滤后的标识，否则使用配置序号；不会输出来源 URL、
query、API 凭据或异常正文。新数据库锁文件目录在 write-through 获取租约之前创建。
门户 retention 删除混合来源摘要前，先把仍在各自保留期内的 ready 成员摘要置为
pending，确保删除或重建故障不会令结构化事实永远失去摘要恢复义务。

### 1c9514a 后续复审修复

- backend 异常只保留稳定类别；清理/摘要警告、索引失败、同步审计与最终审计日志不再
  输出异常正文。故障注入覆盖初始化、清理、摄入、摘要和审计，确认群回复、持久化
  结果及日志均不包含模拟凭据。
- 默认 status 与服务构造共用 SQLite 初始化锁；数据库迁移先取得 SQLite
  `BEGIN IMMEDIATE` 写事务，再检查缺失列，跨连接初始化不会同时 ALTER 同一列。
  digest 状态规范化仅在 v2 迁移执行，后续初始化不再扫描更新事实表。
- 摘要清理分页读取并逐页删除，删除后按保留记录数量推进 offset；不会跳过因前页
  删除而移动的记录。摘要写入保留 persisted bucket 元数据，对旧固定 bucket ID
  可解析恢复。只将该时间/bucket 的保留 ready 成员置 pending，不重排无关摘要。
  来源混合且无法恢复 bucket 的旧摘要保守保留到最长成员期限，避免丢失恢复来源；
  其他已明确过期的旧摘要仍正常清理。

以上均为实际调用链及失败路径修复；未加入通用调度、线程强杀或超时解锁机制。

最终验证：完整足球选择 `250 passed in 27.87s`；相关工具/help/registry 选择
`209 passed in 4.14s`；Python 3.8 grammar/annotation `53 files PASS`。
开发中针对混合摘要的总行数断言先出现 1 项 off-by-one，已按确实删除一个门户行
更正；第一次完整选择 `249 passed / 1 failed` 是编排测试仍期待原始异常正文，
已保留 failed-run/audit 断言并改验安全类别。没有忽略失败或扩大无关修复范围。

Python 3.8 运行边界复核：服务可能在 executor 冷启动线程构造，但异步租约内锁
直到首次 `run_sync`/合法维护调用才在调用方事件循环创建。测试以必须存在 running
loop 的 Lock 构造器模拟该约束，确认 worker 构造不触及 Lock，后续同步与维护在
同一个事件循环仅创建并复用一次锁；HTTP/provider 仍保留原事件循环归属。

### 789b4dd 当前评审收敛

- 维护只把本模块的权限/参数异常作为固定可见拒绝；backend 的 ValueError 或
  PermissionError 走统一失败回复与类别日志。测试确保内部路径/模拟凭据不会回显。
- 已知 mixed 老摘要即便没有 bucket 也按最短成员期限删除；删除前仅按同一
  fetched_at 快照为仍保留的 ready 成员登记摘要恢复义务。未知来源依然使用保守
  保留期。此规则取代上轮“mixed 无 bucket 保留至最长窗口”的临时处理。
- 编排器接受无 max_candidates 的旧 request 时，采用现有 service 的候选限额，
  不再在切片时 AttributeError 丢弃已发现项。实际编排测试验证正数候选入库。
- 重建摘要测试检查 retained 标题确实进入文档、过期 portal 标题不再存在及来源
  metadata，避免仅验证相同 ID 存在。
- JSON/不可信提示不声称消除语义 prompt injection。独立 executor 按服务端
  ToolContext 权限及 PendingAction 执行；来自证据的 admin/confirmation 字符串
  不会创建权限。新增真实 executor 测试覆盖非管理员拒绝、管理员待确认及一般
  confirm_write 待确认，三者均未触发 mutation。安全读取或回复内容仍可能受模型
  解释影响，不为此加入泛化分类器，也不修改其他任务拥有的权限实现。

后续同 head 的迁移竞争意见已核验：完整 v2 标记与既有完整性触发器存在时，
initialize 只读检查并返回，不进入 BEGIN IMMEDIATE 或 DDL。真正未迁移/缺少
触发器时才保留原串行迁移。Agent 本地情报工具的初始化与查询一起移入 executor。
测试持有另一个连接的未提交写事务，暂停真实工具初始化并验证 heartbeat/线程，
释放暂停后仍在 writer 未释放时成功读取，确认已迁移读不会争取写 reservation。
这是 Task04 查询接口的最小共享修改；Task05/07 合并该工具时应保留 offloop 边界。

### 4aabaec 复审修复

schema 标记升级为 `football_intelligence_v3`：仅有 v2 标记及四个触发器的旧库不再
走当前 schema 的只读快速返回，而是经原有串行迁移补齐 `digest_attempted_at`、
`lease_owner` 和索引。已有事实内容、ID、时间和索引状态保持不变；完整 v3 库仍可
在其他连接持有 writer reservation 时只读初始化。旧 v2 fixture 分别缺少两个列
或 retry 索引，并检查升级后的实际查询和重复初始化不取得写 reservation。

修复 Chroma ID 碰撞时，不仅重新分配后续行，也在同一事务把保留原 ID 的最早行
标为 pending（`cleanup_pending` 仍保留）。原向量可能属于任意一条碰撞记录，
retry 因此必须重写双方，而不能信任最早行的 ready 状态。测试预先让共享 ID 的
向量包含后续行正文，验证 retry 后两个独立向量的正文/URL 与 SQLite 各自一致，
事实时间和内容均保留，第二次 retry 不再写入。

历史向量缺少 `source_type` 时，部分 Chroma 后端不会让 `$ne` 匹配缺失字段。
fallback 保留原来按来源/时间预过滤的查询，另做一次同样受结果数、时间和分类约束
但不要求该字段的兼容查询；仅补充确实缺少来源字段的候选，去重后总输出不超过
调用方结果上限。不会扫描全 collection 或无限翻页，也不承诺穷举所有历史向量。
最终再次按来源保留期检查，两种查询都不能恢复明确过期的 portal/mixed 向量。
返回仍明确为未经 SQLite freshness/conflict 核验的 `unverified` 外部证据。
测试使用缺失字段严格不匹配的 fake backend，覆盖分类、时间、链接和不修改原数据。

维护 worker 的完成回调会记录一次固定 action 与净化/限长的异常类型，不输出异常
正文、URL 或凭据。即使请求方已取消/超时，后台最终失败仍可诊断；共享租约仍由
实际 worker 在 finally 释放。真实阻塞线程测试验证取消后竞争租约失败、线程释放
后只记录安全类别并可重新取锁，没有线程强杀或提前解锁。

本轮来源分类意见不采用“media/未知一律 portal”的建议：结构化 `candidate_to_item`
实际也写入 `media`，旧数据无法仅凭相同字段恢复来源。已知 portal 的独立 90 天
边界保持不变；未确认来源继续采用配置的较长保留期，freshness 独立判断为 stale。
已有真实结构化 100 天保留测试及新 media/unknown 查询与向量测试覆盖这一契约，
到 120 天之后不可读取，但读检查不删除原始数据。后续 Task05/07 合并应保留这些
证据/新鲜度/保留期边界，不根据领域或标题猜测并缩短旧数据寿命。

本轮最终验证：完整原 259 项加新增 15 项为 `274 passed in 29.09s`；相关
tools/help/registry 为 `209 passed in 4.44s`；新用例、schema 和维护取消聚焦
选择为 `28 passed in 1.14s`；54 个 Python 文件通过 Python 3.8 grammar/annotation
静态检查。所有本轮测试首跑通过。使用临时 SQLite、fake Chroma 和本机线程，
不包含真实来源请求、QQ 发送、生产数据、ECS、真实 Python 3.8 或真实 Chroma
运行验证。当前 head 的实质 bot review 与中央批准仍是独立门禁。

### 0923a34 四条复审修复

旧/custom request 显式传入 `max_candidates=None` 与缺少此字段采用相同的 service
候选限额；数值零仍为零，不用 truthy fallback 改写零值。实际编排回归覆盖缺少字段
和显式 null，两者都保留发现项、受全局限额约束且不记录来源失败。

缺少 `source_type` 的兼容向量查询在相同时间/分类过滤下扩大候选窗口至
`max(100, n_results)`，再排除已知来源候选和过期记录。两次查询结果按同一 collection
返回的 distance 合并排序、去重后再限制最终输出数，旧向量可以与现代记录竞争，
不再只有现代查询缺少结果时才能补位。缺少 distance 的兼容测试后端保留稳定输入顺序。
这仍是有界近邻检索，不是全 collection 扫描或穷举历史向量：兼容窗口之外的候选
不保证覆盖。输出保持 unverified/需要联网核实，不改变来源保留期或 SQLite 事实。

新增严格缺失字段匹配、按 distance 排序的 fake backend 回归，覆盖在十二条已过期
portal/mixed 候选之后找回保留的旧向量、现代结果已满时旧向量按相关性进入结果、
分类隔离、最终结果上限、查询候选上限及无数据写入。开发文档 `chat-llm.md` 与
`overview.md` 同步移除“刷新情报清空缓存”的旧说明，明确其管理员同步别名语义。

最终完整足球选择 `282 passed in 26.90s`（原 274 加新增 8 项），相关
tools/help/registry/零限额选择 `209 passed in 4.02s`；54 个 Python 文件通过
Python 3.8 grammar/annotation 静态检查。首次聚焦 `59 passed / 1 failed` 揭示
service 在进入 orchestrator 前也转换了 null，已在实际服务边界统一修复；下一次
`60 passed / 1 failed` 是旧测试仍要求来源接收同一个 null request，已改验真实
限额副本及原 request 未被改写。最终完整选择全部通过。没有执行真实 Chroma、
来源网络、QQ、Python 3.8 runtime 或部署验证。

### e88be22 后续四项修复

旧 Agent `search_football_news` 兼容入口将整个同步 SQLite/Chroma 读取及结果格式化交给
executor，异步工具入口保持不变。真实 Agent adapter 的暂停初始化测试分别阻塞两种后端，
确认 worker 不在事件循环线程、心跳继续前进且结果返回；不另建搜索实现。分类参数使用
`FootballKnowledgeQuery.category` 对 SQLite 原有 category 列过滤，避免把 portal 的分类
误当 competition。原有 competition 过滤不变；分类匹配的 portal 结果可直接获得 fresh、
来源和链接，无需依赖 Chroma。Task05 合并时应保留该内部兼容入口及 offloop 读取边界。

发现请求从当前已持久化审计 run 的 SQLite rowid 推导轮转起点，不新增配置、JSON 状态
或调度平台。全局候选数和每请求限额仍严格限制实际摄入；连续 run 从不同主题开始，
重建 service 后仍继续轮转。测试使用三个每次足以占满额度的主题、全局 cap=1，逐次验证
三个主题实际写入 SQLite，且不改写调用方请求。

保留期增大后，仍在新保留范围内的 cleanup_pending 行先恢复 pending，保留原始事实、
身份和时间，并恢复 pending digest 义务；随后使用既有 retry/rebuild 重建实际向量。
仍过期的 portal 行按自己的90天边界继续清理，不因结构化保留期延长而复活。四个真实
维护测试覆盖删除向量前失败、删除向量后 SQLite 清理失败，以及 retry/rebuild 两条恢复
路径。恢复资料仍按独立 freshness 判 stale，不重新标成最新新闻。

完整足球选择 `305 passed in34.33s`（原297加8），相关工具/help/registry/零限额选择
`209 passed in4.40s`，最新复审文件 `31 passed in1.54s`，54文件通过 Python3.8
grammar/annotation 静态检查，未执行原生3.8运行时。首跑最新文件30过1失败，原因是
SQLite 心跳测试释放暂停后误走未模拟的 Chroma 初始化并超时；已明确模拟两种 fallback
并设置临时向量路径，未修改生产保护来使测试通过。通过的验证使用临时 SQLite/fake
Chroma，不提供实际 Chroma/provider/QQ/ECS 运行结论。

共享 safe_write 证据诱导写入缺陷仍未解决；本轮新增的同类意见也保留未解决，并沿用
既有复现及协调依赖。没有将生产证据标签视作授权，也未并发修改 task06 的共享权限实现。
三条固定 INDEX_STATUSES SQL 字面量告警仍按实际无不可信输入调用链回复，不增加 ORM。

### 9bf6ad3 后续复审核验

新增空字符串/纯空格 Chroma ID 的真实 retry 回归：从 ready 行开始，经公开异步维护入口
生成替代 ID 并实际写入向量，保留事实列、时间和 URL，第二次 retry 不重复修复。
当前 `ensure_repair_identities` 已将替代 ID 行改为 pending；无需另加生产补丁。
摘要重建测试补齐重建后的两个成员断言，不能只验证重建前的完整快照。

schema 三处 SQL 拼接只接收模块内固定 `INDEX_STATUSES` 元组构造的 SQL 字面量列表，
不接收用户、来源或数据库中的字符串；同一轮重复的 OpenGrep 告警使用此调用链证据回复。
这不是 SQLAlchemy 调用，也不需要新增 ORM。状态写入已有 store 校验和数据库触发器。

新证据诱导写入意见仍需共享权限边界协调：足球证据的 JSON 包装、限长和信任声明不会
证明模型不受诱导。离线复现使用真实 `remember_user_preference` 注册和 executor，替换
memory store 为假实现；用户只问新闻时，模型构造的 safe_write 调用仍得到 ok 并触发一次
假写入。现有确认仅约束 confirm_write/admin_action。此为有效未解决问题，不能把已有
受控工具拒绝测试当作 safe_write 修复。Task06 正在修改共享策略和工具集成；需要协调其
授权契约及运行时证据来源处理，避免本工作区并发重写共享权限或全局改变普通用户偏好流程。
交接保留该 review thread 未解决，待中央分派此共享边界修复；不声称 bot 批准或可合并。

### 66d71f5 三条复审修复

索引状态在 store 与 SQLite 两层统一限制为 `pending`、`ready`、`failed`、
`cleanup_pending`。`mark_index_status` 对空值、未知值等直接拒绝，不改状态或
重试时间；数据库 insert/update 触发器使用相同的模块常量。schema v5 经现有
串行迁移把历史无效状态改成可修复的 pending，保留其他事实列、ID、时间、
digest 状态和合法 cleanup_pending，不重建事实表。缺失触发器也会修复；完整
已迁移库仍走只读快速返回。旧 v2 测试 fixture 去掉新触发器以保持真实旧版形态。

write-through 的实际 executor future 现在经 shield 等待，并注册完成观察回调。
调用方取消或超时后，worker 仍在原有 finally 中释放租约；晚到的失败会记录一次
净化、限长的异常类型，不输出异常正文、URL、来源内容或凭据。没有强杀线程、
提前释放租约或重放已开始的写入。真实线程测试覆盖取消/超时与晚到成功/失败：
暂停 default-store 初始化时竞争租约失败；释放线程后成功事实可见或失败安全
日志可见，并可重新取锁，无未观察 future 异常。

空显式请求测试加入真实过期 SQLite 事实、对应向量和过期 digest 向量，且事实
仍有 pending digest 义务。执行后逐列比较全部事实、深拷贝比较全部向量并核验
两种过期向量仍存在，同时禁止初始化索引和访问来源。这样即使错误链路先清理
过期数据再返回，也无法通过该测试；空请求仍只新增审计 run。

本轮聚焦 `33 passed in 2.25s`，完整足球选择 `295 passed in 29.06s`（上一轮
286 加 9 个新参数化用例），相关 tools/help/registry/零限额选择
`209 passed in 3.79s`；54 个文件通过 Python 3.8 grammar/annotation 静态检查，
不是原生 Python 3.8 执行。测试均首跑通过，使用临时 SQLite/fake Chroma/本机
线程，无实际来源网络、QQ、生产数据或部署。Task05/07 合并须保留 v5 状态迁移、
cleanup_pending 语义及 worker 自持租约；当前 head 实质 bot review 仍需独立通过。

### 当前复审：来源限额与联赛 fallback

直接调用 `FootballSyncService.run_sync` 时，无请求、缺少 `max_candidates` 的旧请求
均转换为已有的 `FootballSourceRequest`，保留 query、event_types 和时间窗口，再设置
本来源可用的剩余全局额度。有显式限额的请求仍复制后收窄，不修改调用方对象。
门户适配器把额度继续传给 HTML 解析器；结构化 orchestrator 与 service 使用 `islice`
逐项消费，额度用完后不继续展开来源返回的惰性集合。来源自身仍须遵守请求限额；
service 无法撤销一个忽略限额的外部 provider 在返回之前已经完成的分配。

向量新增独立 `league_category` 元数据：优先使用结构化 competition，其次使用门户
category，将联赛名称大小写、空格和连字符归一为分类键，例如 `Premier League` 对应
`premier_league`。原 category/event_type 内容及 SQLite 事实不因此改写。联赛检索在
排名前允许匹配原 category 或 league_category；旧门户及缺少 source_type 的档案查询
维持原筛选与保留期，新 fallback 仍明确标注 unverified，不冒充已核验的新消息。

新增和更新向量均写入联赛字段；已有向量可通过原 retry/rebuild 维护入口从 SQLite
competition/category 修复，不删除历史事实或无关向量。回归经实际 Agent 搜索入口验证
add、update、retry、异步 rebuild 后能找到指定联赛的结构化事实、保留来源链接，并
排除另一联赛；读取不修改向量。修复前后的事件类型、原时间和 Chroma ID 均保留。

三条 schema SQL 告警的实际输入仍只有模块内固定 `INDEX_STATUSES` 元组生成的字面量，
没有用户、来源内容或数据库字段进入 SQL 拼接。现有状态迁移及 insert/update 拒绝
测试继续通过；本轮依据调用链说明其不适用，不引入 ORM 或改写 schema。

最终验证：完整足球选择 **319 passed in 28.35s**（此前 310 加 9 个新用例）；相关
tools/help/registry/零限额选择 **209 passed in 4.04s**；55 个文件通过 Python 3.8
grammar/annotation 静态检查，未运行原生 Python 3.8。首次新增测试误用了 pytest 的
request 保留参数名；修正后 34 项通过、3 项 fallback fixture 失败，原因是 mock 了门户
子类而实际工具调用基类。修正基类隔离后聚焦 37 项通过，再增加真实 rebuild 用例并
完整通过 319 项。全部事实与向量验证使用临时 SQLite/fake Chroma，无真实来源或 QQ。

三个已有同因共享 safe_write 授权线程仍为有效阻塞：本轮离线实际 executor witness
仍得到 `status=ok`、`fake_memory_writes=1`、`user_requested_write=false`。来源标签和
编码无法授予或证明用户写入意图，本任务没有并发改写共享 executor/policy 的授权契约。
这些线程保持未解决，需协调器分派共享权限修复并通过当前 head 实质评审后才可合并；
本轮足球功能与静态检查通过不代表该权限缺陷已修复。

### 当前 head 后续复审

- 过期事实替换现改为一个 SQLite 事务：只有仍处于 `cleanup_pending` 且 ID/时间戳匹配的旧事实，才会被原位更新为新 `pending` 观察。事务提交前崩溃会回滚为旧恢复行；提交后崩溃或新向量写失败时，新事实可由普通 retry 修复。
- 门户 HTML 链接解析使用惰性匹配并在达到有效候选上限后停止扫描。零上限不扫描内容。
- 联赛过滤同时比较 portal 原分类和结构化 competition 归一值；event type 不被联赛键改写。
- 用户查询的 `days` 搜索窗与事件类型 freshness 分离。仅在请求窗内且符合事件 freshness 的候选标 fresh；无此类候选时保留 SQLite 保留范围内的历史候选，但标 stale 并要求联网核实。
- source/topic cursor 在每次 provider 调用完成或失败后推进，且按实际尝试数轮转；同步请求在 provider 尝试前中断不会跳过该 pair。
- 旧 SQLite migration 测试通过兼容重建 schema 模拟移除列，不依赖 SQLite 3.35 的 `DROP COLUMN`。

本轮最终足球回归与相关工具/help/registry 检查结果见交接 JSON；Python 3.8 grammar/annotation 检查 56 个文件通过（宿主 Python 3.10 静态检查，非原生 3.8）。过期替换使用子进程在事务中退出验证恢复性；无生产 SQLite/Chroma、QQ 或来源网络访问。共享 `safe_write` 授权缺陷仍由协调器处理，不能以本轮测试通过替代权限修复或 bot gate。

### 当前 head：清理索引与权限边界复核

过期事实选择现在分别按 `source_type='legacy_portal'` 和其余来源查询，两个分支都使用参数化的常量 cutoff；既有 `idx_football_news_fetched_at` 可服务 `fetched_at` 范围扫描。删除同样按来源类别和固定 cutoff 分批执行，并在 DELETE 谓词中重新核验 cutoff/来源，保留并发更新后不误删新鲜记录的保障。NULL/未知来源仍沿用原 structured 保留期，不根据猜测缩短旧数据保留。新增测试检查两个 `EXPLAIN QUERY PLAN` 均使用该索引，并验证 portal90天、structured120天及 NULL 来源边界和删除结果。

当前 Sourcery 的重复 safe_write 线程指向真实的共享 Agent executor 授权缺陷：单靠 evidence 标签、JSON 包装或提示语无法授权或隔离持久写入。该权限层由 task06 所有，本轮不并发重写其共享策略；这些线程继续保持未解决，直至协调后的 executor 边界修复在此 PR 集成并由当前 head 实质 review。三处 SQL 状态列表告警只涉及模块内固定 `INDEX_STATUSES` 常量生成的 SQL 字面量，不接受用户/数据库输入；不引入 SQLAlchemy，保留已有写入校验/触发器。

本轮验证：football sync/storage/service/maintenance 选择 **286 passed in 28.26s**；Agent football search/freshness 选择 **30 passed in 0.77s**；变更 Python 文件 Python 3.8 grammar 检查 **2 files passed**；`git diff --check` 通过。验证使用临时 SQLite，不调用真实新闻源、Chroma、QQ 或运行时数据。共享 safe_write 线程仍是显式权限阻塞，不视为已解决或 bot 批准。

### 当前 head 复审补充

类别检索不再依赖 Chroma 对原始字符串的精确元数据过滤：在既有有界候选窗内，统一归一化 `category` 和 `league_category` 后过滤，兼容旧向量只保存 `Premier League` 显示形式的记录，同时排除无关联赛。SQLite 查询窗在陈旧 fallback 前先排除超出请求窗的事实；事件 freshness 与保留期仍独立。足球搜索失败日志只记录异常类型，不泄露后端异常正文、路径或凭据。清理事务仅回报实际 SQLite 删除的 ID；向量删除与 SQLite 删除之间观察到的新鲜 SQLite 行改为 `pending`，保持可见并能由普通 retry 修复。Write-through 遇到仍在保留期的 `cleanup_pending` 重复事实时恢复其索引/摘要义务，而不改写原事实身份或时间。

最终足球回归 **341 passed in 41.61s**；tools/Agent registry/help/freshness 回归 **225 passed in 4.86s**；12 个变更 Python 文件通过宿主 Python 3.10 的 Python 3.8 grammar 检查，非原生 Python 3.8 执行；`git diff --check` 通过。新增测试覆盖旧 league 显示值、窗口内陈旧/窗外遗漏、异常正文脱敏，以及向量删除后并发 SQLite 刷新仍保留并经 retry 修复。共享 Agent `safe_write` 对未请求持久写入的授权缺陷仍由共享 policy/executor 边界修复，不在本 football 分支并行改写。

### Current-head review follow-up

Discovery-pair cursor advancement occurs after successful ingestion; a failed ingestion leaves the prior cursor unchanged so the in-memory-only batch is retried. A timed-out lazy source advances past only that attempted source/request pair before exiting, ensuring later pairs get a turn while the timed-out pair is retried on a later cycle. Current-schema fast-path checks required news columns, `lease_owner`, repair indexes, cleanup tables and triggers before returning; a missing cleanup table is recreated. If digest-status triggers are missing, legacy invalid values are normalized to `pending` as the trigger repair runs. Chroma search caps both primary and compatibility queries to the collection's actual size, keeps the compatibility candidate request observable in tests, and uses the portal retention window even when the configured structured retention is shorter; source-specific filtering still enforces each source's own expiry.

Regression tests cover interrupted ingestion and retry, repair of a current-version schema missing columns/indexes, digest-status repair after a missing trigger, small Chroma collections, and uppercase legacy league categories.

Verification for this follow-up: football selection **346 passed in 36.90s**; related tools, registry, help and freshness tests **225 passed in 3.98s**; 9 changed Python files passed Python 3.8 grammar parsing on host Python 3.10; `git diff --check` passed. No native Python 3.8 runtime, live Chroma, provider, QQ, or deployment verification was performed.

### Bounded recovery follow-up

- File leases use the normalized real database path, so symlink aliases of the same SQLite database share one lock file.
- The legacy portal service applies `ARTETA_FOOTBALL_SYNC_MAX_CANDIDATES` through the existing shared settings loader; the service-level global cap remains the final bound.
- Malformed digest bucket metadata is treated as unknown and follows the conservative cleanup/requeue path instead of aborting cleanup.
- Digest retry persists its last processed SQLite row ID in the existing cursor table. Each bounded pass continues after that row and wraps when needed, preventing a long old backlog from indefinitely starving later facts; attempt marks and cursor advancement are committed together.

Focused regressions cover symlink-lock contention, configured portal candidate limits, malformed digest metadata, and a multi-pass old-backlog/new-row fairness case. No separate lease or cursor store was introduced.

Validation for this round: football-related selection **350 passed in 36.91s**; related tools, registry, help and freshness tests **225 passed in 4.53s**; 7 changed Python files passed Python 3.8 grammar parsing on host Python 3.10; `git diff --check` passed. Native Python 3.8 runtime and production backends were not exercised.
# Current-head follow-up

- Source adapters normally return materialized candidate lists. Compatibility
  lazy iterators are consumed off the event loop with the remaining candidate
  cap. Cancellation retains the lease until the worker completes; Python cannot
  safely kill a blocked iterator thread.
- Expired SQLite/vector cleanup is processed in bounded pages while preserving
  cleanup-pending marking, vector deletion, and SQLite confirmation ordering.
- Fresh query timestamps now describe only the returned fresh candidates;
  stale-only fallback continues to report its newest stale observation.
- If Chroma's count call is unavailable, search still attempts the bounded query
  and returns the readable query result/error instead of a mojibake count status.
- SQL scanner reports on schema status fragments and bounded `IN` placeholders
  are fixed trusted SQL structure: status values come from the module constant,
  and placeholder count comes from the number of IDs while values remain bound
  parameters. No request/source text is interpolated into those statements.

### Trust, replacement, and search follow-up

- Write-through now persists only observations whose configured source rank is
  at least `trusted_reporter`; unknown/public sources are rejected before
  SQLite or Chroma mutation. This narrows shared-cache ingestion without
  changing the independent Agent `safe_write` permission boundary, which
  remains a coordinated shared-executor blocker.
- An expired observation is durably replaced in SQLite before its old vector
  is deleted. If indexing the replacement fails, the new pending/failed SQLite
  row remains repairable and the old vector is no longer the only surviving
  copy. If deletion of the old vector itself fails, the fresh SQLite row and
  new vector remain authoritative; the leftover vector is expired by its own
  metadata and is eligible for normal bounded retention cleanup. Tests cover
  interrupted SQL replacement, failed vector write, failed old-vector deletion,
  and maintenance retry.
- Lazy source iteration shares the configured discovery deadline. A timeout
  records a failed source and returns without waiting for a blocked iterator;
  the shared lease remains held until both the lazy worker and final run-audit
  storage operation complete, because Python cannot safely stop a thread that
  may still be running.
- Chroma count now preserves a genuine zero (no query is issued) and returns
  `None` on count failure. When count is unavailable, both search attempts use
  bounded requested/compatibility limits rather than fabricating a one-item
  collection size.

Validation for this follow-up: focused current-review selection **156 passed**;
the complete football selection passed **347 tests**, and related tools/help/
registry/freshness selection passed **209 tests**. The seven changed Python files
passed Python 3.8 grammar parsing on host Python 3.10; this is not native Python
3.8 execution. `git diff --check` passed. All tests use temporary SQLite/fake
Chroma and local workers; no real source, QQ runtime, or deployment was used.
The replacement rollback witness now proves the SQL trigger itself executed
before asserting that its abort left the original row intact.
The repository-root path calculation in `config.storage_paths()` was checked:
three `dirname` operations from `plugins/arteta_football_intelligence/config.py`
resolve to the repository root; no path change is warranted. SQL scanner
warnings still concern only trusted module constants and bound SQL parameters.
## Current-head review follow-up: durable vector cleanup and bounded discovery

An expired duplicate replacement now records the superseded Chroma ID in the
SQLite-owned `football_chroma_cleanup` table in the same transaction that
switches the fact row to its replacement. If deleting that old vector fails,
or the process stops before cleanup completes, the next canonical sync/retry
cleanup reads a bounded page of pending IDs, retries deletion, and removes the
tombstone only after Chroma confirms deletion. This keeps the retry record
durable without changing the replacement fact or introducing a separate job
system.

Write-through rejects a caller that supplies only one of its SQLite/Chroma
stores before starting its worker; it will not silently discard the injected
store and write to defaults. The structured orchestrator returns a lazy bounded
candidate conversion to `FootballSyncService`, whose existing worker consumes
the iterator within the source deadline while retaining the sync lease.

Digest retry queries with an ID cursor now have a matching
`(digest_status, index_status, id, digest_attempted_at, fetched_at)` index.
The test runs `EXPLAIN QUERY PLAN` on both actual cursor SQL branches and checks
that SQLite uses this index without a temporary sort. Source trust rejection
also asserts that no Chroma vector was written.

Focused verification for this follow-up:

```text
python -m pytest tests/test_football_intelligence_storage.py tests/test_football_intelligence_write_through.py tests/test_football_intelligence_orchestrator.py tests/test_football_sync_review_fixes.py -q --tb=short
64 passed
```

### Current-head review follow-up

- The schema fast path now verifies `football_chroma_cleanup`; if a database has
  the current migration marker but that recovery table is missing, normal
  initialization recreates it before sync/maintenance accesses it.
- A lazy-source timeout advances the persisted discovery cursor past the
  attempted source/request pair before exiting. Later pairs receive a turn on
  the next run, while ingestion failures still leave the cursor unchanged for
  retry.
- Search's requested window is capped by the maximum of structured retention,
  configured store retention, and the portal's 90-day retention. The existing
  source-type predicates continue to enforce each source's own expiry.
- Regressions assert actual configured candidate limits and ingestion counts,
  both primary/compatibility Chroma queries and their collection-bounded
  limits, the portal-only 60-day result with a 30-day structured setting, the
  missing cleanup-table repair, and cursor progress after a lazy timeout.
- All manual sync and maintenance handler annotations now accept the generic
  OneBot `MessageEvent`, so the authorized global admin can use the same
  canonical commands in private or group chats; user-ID authorization remains
  enforced before sync or maintenance work.

Validation: six focused regressions **6 passed**; complete football selection
**364 passed in 37.57s**; related tools, registry, help and zero-cap tests
**209 passed in 3.90s**; eight changed Python files passed Python 3.8 AST grammar
parsing on host Python 3.10; `git diff --check` passed. Native Python 3.8 was not
run. The shared executor's evidence-derived `safe_write` authorization finding
is outside this sync-owned implementation boundary and remains unresolved for
the shared policy owner; this handoff does not claim merge approval.

### Latest review regression follow-up

- Lazy iterators that yield candidates and then raise now return the yielded
  bounded candidates for ingestion while recording the source failure; the run
  remains failed/partial rather than counting the source as healthy.
- Expired `cleanup_pending` write-through matches use the existing compare-and-
  replace transaction. The new observation remains repairable if indexing fails,
  and the old vector is removed only after the replacement row is committed.
- Pending ingestion reserves each Chroma ID inside `BEGIN IMMEDIATE`. If a
  legacy row occupies the deterministic ID for a different fact, ingestion uses
  a stable URL/hash-derived alternate ID and passes that exact ID to Chroma;
  repeated collisions return a bounded failure instead of a duplicate result.
- An actual registered `safe_write` authorization gap was reproduced at the
  shared Agent executor. This PR does not claim source labeling as authorization
  and leaves that shared permission boundary to its policy owner.

Validation for this follow-up: the focused lazy-source, ID-collision,
cleanup-replacement, and schema cases **22 passed**; complete football selection
**368 passed**; related Agent/tools/registry/help/freshness tests **227 passed**;
seven changed Python files parsed with Python 3.8 grammar on host Python 3.10;
`git diff --check` passed. Native Python 3.8 execution was not run.
