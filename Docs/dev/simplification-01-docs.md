# 精简任务 01：文档与帮助对齐当前实现

协调器复核补充：延迟回复属性测试捕获实际传入发送函数的完整正文，验证等于去除旧好感度标记后的正文，防止清理结果被忽略时测试误通过。`DAILY_SUMMARY_ENABLED` 是 NoneBot 配置键，`SUMMARY_ENABLED` 是读取该键后的模块变量，两者不是互斥配置项；静音授权和全部入口校验由任务 09 实现，本 PR 仅如实披露现状。

日期：2026-12-13。分支：`refactor/simplify-01-accurate-docs`。

## 发散检查与收敛范围

检查了命令注册、消息前缀、模型网关、主聊天发送、评分、群静音、全局电源、定时任务、传统权限和 Registry 权限的相邻边界。重点风险为不存在的入口、过期供应商配置、把已实现写成已开启、把固定特权账号误写为普通群管理员，以及手动周报被误认为全群广播。

本轮将 README、用户功能表、指令表和运行时帮助统一到现有实现；不引入第二套配置或命令注册表，不增加新的开关，不为不存在的 Pro 画图保留假兼容入口。现有 `画图` 与消息前缀 `图生图` 已共用一套生图服务，不存在待删除的 Pro 实现。所有命令和别名从插件 AST 核对，避免为了生成帮助而 import 含注册副作用的插件。

帮助菜单补全现有命令，并在 HTML 失败时使用既有战术板，两个渲染器均失败时发送文本。此处沿用帮助自己的渲染路径；主聊天 Cream HTML → Cream PIL 不受影响。帮助公开可读，展示管理命令不授予权限，不访问群数据、不调用管理动作。

## 源码依据与准确边界

| 主题 | 源码依据 | 对外说明 |
| --- | --- | --- |
| 模型配置 | `arteta_model_gateway.py`、`dashboard-provider-configuration.md` | 非生图统一 Magpie `group/artetabot`；生图独立；旧上游模型配置不再作为有效接入指南。 |
| Cream 回复 | `arteta_chat.send_agent_answer_message` | 短句也先 HTML；失败用 Cream PIL；专用命令不作同样承诺。 |
| 信任度 | `process_chat`、`response/favorability.py`、`apply_favor_change` | 主聊天依次清理旧 marker、按输入/回复确定性评分、写入结果；0/+2/+3/-1/-3/-8，价值贡献规则先于持续贡献规则；不调用旧 `extract_favor_marker` / `check_keyword_penalty` 双轨评分 helper；特权账号例外，新成员首写保护。 |
| 指令清单 | 顶层 `plugins/*.py` 的 `on_command` 与 `arteta_image.img2img_cmd` | 完整命令/别名；图生图不是斜杠命令；积分榜只经对话查询。 |
| 手动周报 | `handle_weekly_manual`、`_generate_and_save` | 固定特权账号，`group_ids=[event.group_id]`，目标当前群；`publish_to_groups` 仍遍历所有 bot，同群多 bot 会重复投递。知识文件写入失败也被忽略，仍可能发布并提示成功；并发生成没有写入锁，较早生成、较晚完成的报告可能覆盖更新的知识文件。 |
| 定时周报 | `weekly_news_job`、`publish_to_groups` | 开关、电源及可用 bot 决定能否发送；多 bot 时群列表会被覆盖，最终 targets 再由每个 bot 遍历，存在漏发和重复发送风险。手动/定时投递与写入失败由任务 10 跟进修复。 |
| 日报日期 | `daily_summary_job`、`handle_manual_summary` | 用本地午夜时间戳加固定 86400 秒算当天结束；夏令时切换日边界不等于下个本地午夜，可能错分消息。任务 10 跟进修复。 |
| 日报 | `arteta_daily.py` | 手动当前群；定时当天有记录的群；定时开关不拦截手动入口。多个 bot 同在目标群时定时摘要可能重复投递。 |
| 图片预处理 | `arteta_image.preprocess_reference_image` | 非正方形参考图按比例完整贴到白色正方形画布，再缩放 1024×1024；不是裁剪，已有文档描述与当前实现一致。 |
| 独立积分榜模块 | `plugins/arteta_standings.py` | 文件仅保留 DEPRECATED 说明，不注册命令；实时积分榜问题当前走主 Agent 路由。用户提供的 AGENTS/CLAUDE 目录树是历史快照，本轮不改写。 |
| 足球资料 | `arteta_chat.handle_refresh`、`arteta_football_news.py`、`arteta_football_intelligence/config.py` | `刷新情报` 仅清理自身缓存并获取/展示本次情报；主聊天不读取这份缓存，不能宣称影响后续聊天。全局新闻同步另有入口，新情报链路有独立启用条件。 |
| 群/全局开关 | `arteta_mute.py`、`arteta_chat.py`、`arteta_power.py` | 显式 `chat_cmd` 检查静音；`handle_mute` 无角色校验，任意成员能禁用该路径。独立 `at_cmd` 没有相同 mute 检查，静音后 @ 仍可能收到回复；任务 09 跟进授权及全路径静音边界。 |
| 权限 | 传统 handler 的 `ADMIN_QQ`、Registry Executor | 固定特权账号不是任意群管理员；传统入口不自动走工具二次确认。 |
| 旧修复台账 | `refactor-evidence.md` | 按追加指示更新 c3f309e/af7f59d 的无进度消息 witness；验证又发现 2898f9a/d26002f 的 Cream witness 已改名，同步修正。 |

Registry 缺省关闭；自主唤醒配置在当前源码缺省为 true，但还依赖 Registry。新足球情报、knowledge-first 和 write-through 缺省关闭。本文没有读取或断言线上环境值。

## 并发任务与共享契约

已读取主协调器的 `artifacts/simplification-20261213/architecture-contract.md`。其中未来统一策略键、默认关闭的订阅/娱乐、管理员控制的群发布等是后续任务约束，当前分支尚无对应实现，不能预先宣传已完成。其他任务改动合并后应重新核对用户文档与命令清单。

本轮不改用户提供的 `AGENTS.md` / `CLAUDE.md` 历史架构约定；其中旧 marker-based favorability 描述和独立 standings 插件目录项均为历史快照，不符合当前实现。面向用户的 README/指令表/功能概览和本说明以当前实现为准，不将这些历史条目当作运行时行为。`Docs/dev/favorability.md` 已将旧评分章节标为历史，并提供当前 runtime 行为说明。

本轮除用户追加指定的 `Docs/dev/refactor-evidence.md` witness 台账及对应说明外，不修改其他任务的职责文件。保留传统命令、数据和现有权限，无数据库迁移、无新依赖、无 ECS 部署、无实际 QQ 发送。帮助菜单渲染失败时纯文本会清理颜色/强调标签，失败日志只记录异常类型，不包含异常正文或帮助内容；消息图片测试用结构不同的 image segment 哨兵，不能让裸 bytes 通过。

复审核查时 `origin/main=db89601404f40913ddea1d81ce61cf3f4e285752`，本分支已基于该提交；GitHub 未见任务 09/10 的开放 PR，当前主分支也未包含其静音授权、日报 DST 或周报投递修复。这里只记录已确认缺陷及归属，不提前宣称安全边界修好。单 bot 正常路径：手动周报仅当前群、定时周报遍历该 bot 加入的群；多 bot 路径不保证恰好一次投递。每日摘要在多 bot 共群时可能重复；重叠周报生成也没有并发写保护，可能较旧者覆盖较新者，均归任务 10 跟进。后续任务合入时需同步更新这些限制及对应现状测试。

## 验证

新增文档契约测试覆盖全部注册命令/别名、消息前缀、链接、权限标注和启用条件。帮助测试覆盖公开读取、完整菜单、HTML 成功、直接 PIL、HTML 失败回退、双渲染失败纯文本及单次发送。周报测试从真实 handler AST 隔离执行，验证普通成员/群管理员/群主拒绝、手动当前群、定时全群、开关/电源与生成失败；不 import 插件，不触发数据写入或 QQ 副作用。

追加复审覆盖：命令 matcher 与手动 handler 的注册关联；主聊天确定性评分调用链；管理指令权限整段精确匹配（不能同时声称普通群管理员也有权）；将真实 `publish_to_groups` 接到 handler，经 stub bot 的 `call_api` 断言实际投递群 ID 和图片 segment，而非仅检查 publisher mock。单 bot 手动/定时投递、当前多 bot 手动重复与定时覆盖漏发、渲染失败纯文本、空报告/无 bot 不发送均有隔离验证。多 bot 用例刻画待任务 10 修复的现状，不把错误行为当成目标契约。图片预处理文档复核了源码的白边补方形实现；实时帮助与别名检查强化为“别名必须与对应命令在同一行且作为完整 token 出现”，防止其他行的子串误通过。

原 PR head 的首次实现验证结果：

```text
python -m pytest tests/test_arteta_help.py tests/test_accurate_docs.py tests/test_arteta_favorability.py tests/test_chat_historical_properties.py tests/test_historical_properties.py::test_default_qq_reply_always_uses_cream_and_sends_exactly_one_image tests/test_refactor_witnesses.py::test_historical_fix_ledger_names_real_checks_for_every_baseline_fix tests/test_refactor_knowledge_properties.py::test_all_runtime_python_sources_parse_as_python38 -q --junitxml=artifacts/simplification-01/focused-tests.xml
41 passed in 49.54s

python tools/verify_features.py --suite commands
2 passed: plugin_imports (16 modules), local_feature_health
report: artifacts/verify/20261213-112648/report.json

python -c "from plugins.arteta_agent.response import contract; import pytest; raise SystemExit(pytest.main(['tests/test_arteta_chat_commands.py', '-q', '--maxfail=1']))"
27 passed in 0.43s
```

修改的三个 Python 文件另以 `ast.parse(..., feature_version=(3, 8))` 全部通过。上面的全仓运行时 AST 检查也通过；AST 只证明语法兼容，不替代完整 Python 3.8 环境或 QQ/NapCat 联调。

复审修复 head 的最终聚焦验证：

```text
python -m pytest tests/test_arteta_help.py tests/test_accurate_docs.py tests/test_arteta_favorability.py tests/test_chat_historical_properties.py tests/test_historical_properties.py::test_default_qq_reply_always_uses_cream_and_sends_exactly_one_image tests/test_refactor_witnesses.py::test_historical_fix_ledger_names_real_checks_for_every_baseline_fix -q
41 passed in 49.01s

python tools/verify_features.py --suite commands
2 passed: plugin_imports (16 modules), local_feature_health

python -c "import ast, pathlib; paths=[pathlib.Path('plugins/arteta_help.py'), pathlib.Path('tests/test_arteta_help.py'), pathlib.Path('tests/test_accurate_docs.py')]; [ast.parse(p.read_text(encoding='utf-8'), filename=str(p), feature_version=(3, 8)) for p in paths]; print('Python 3.8 AST: 3 files passed')"
Python 3.8 AST: 3 files passed
```

首次扩大回归发现既有聊天测试的隔离 stub 缺少 `get_group_policy`，单跑 `python -m pytest tests/test_arteta_chat_commands.py -q --maxfail=1` 同样在导入 `response.contract` 时失败。预先导入真实 `response.contract` 后 27 项通过，证明存在收集顺序依赖；本轮不修改该文件或把这次失败算成普通 pytest 通过。历史 witness 首轮还指向已改名的 Cream 测试，修正后上面的 ledger 全量名称校验通过。已知 memory 渲染 stub 基线问题不在本轮修复范围，未用全量测试覆盖本轮失败。

本轮追加复审验证（基于 `db89601`，保留 PR #4）：

```text
python -m pytest tests/test_arteta_help.py tests/test_accurate_docs.py tests/test_arteta_favorability.py tests/test_chat_historical_properties.py tests/test_historical_properties.py::test_default_qq_reply_always_uses_cream_and_sends_exactly_one_image tests/test_refactor_witnesses.py::test_historical_fix_ledger_names_real_checks_for_every_baseline_fix tests/test_refactor_knowledge_properties.py::test_all_runtime_python_sources_parse_as_python38 -q --junitxml=artifacts/simplification-01/review-followup.xml
52 passed in 53.02s

python tools/verify_features.py --suite commands
2 passed: plugin_imports (16 modules), local_feature_health
report: artifacts/verify/20261213-123145/report.json

python -c "import ast, pathlib; paths=[pathlib.Path('plugins/arteta_help.py'), pathlib.Path('tests/test_arteta_help.py'), pathlib.Path('tests/test_accurate_docs.py')]; [ast.parse(p.read_text(encoding='utf-8'), filename=str(p), feature_version=(3, 8)) for p in paths]; print('Python 3.8 AST: 3 files passed')"
Python 3.8 AST: 3 files passed
```

已重读更新后的 `fix-01.md` 和 PR #4 的全部实时线程；协调消息提到的 `live-pr-01.json` 当时不存在，现有快照名为 `live-pr-4.json`，因此以 GitHub GraphQL 的完整实时线程为准。验证也覆盖此前帮助纯文本清理、渲染失败日志、图片 segment、完整别名、公开命令表链接和 `盒` 必须 @ 的修复，未撤销这些修复。Sourcery check 成功不等于 reviewer APPROVED；审批状态在交接 JSON 中按实际 head 记录。

随后 Sourcery 在 head `9aeedeb` 新增 8 项复核意见，处理结果：周报并发写覆盖和定时日报重复有源码确认，已在用户/开发文档披露并归任务 10；图生图“裁切”意见与源码不符，`preprocess_reference_image()` 实际保留整张图片并白边补方形，新增实际像素测试；帮助新增小写 `a`，并将别名断言加强为同一命令行上的完整 token；异常日志测试断言 renderer 异常类型可见、异常正文不可见；standings 入口明确由主 Agent 承担，旧独立插件 `DEPRECATED=True` 且无 matcher；favorability 文档明确 runtime 是当前权威，AGENTS/CLAUDE 是未改写的历史快照。新 head `a364a1a` 的 55 项定向结果、3 文件 Python 3.8 AST 和 commands verifier 2 项均通过，报告 `artifacts/verify/20261213-124445/report.json`。

Sourcery 对 `a364a1a` 的 fresh review 再提出 1 项测试强度意见：命令清单与好感度主链断言需证明真实注册/评分 delta 传递。现在 matcher 登记测试只执行模块顶层 `on_command` matcher 赋值的隔离 AST 语句，不计入未调用函数里的 matcher，并加入该误放场景测试；聊天历史属性测试执行 `process_chat` 的实际延迟回复主体并断言传给 `apply_favor_change` 的 delta 等于运行时 deterministic evaluator 结果。随后复审确认普通群成员仍可切换静音且 `at_cmd` 路径未检查静音；文档明确区分该不安全授权和 @ 绕过限制，均归任务 09，不在 task01 改运行代码。README quick start 也修正为 PowerShell 的 `Activate.ps1`。价值规则重叠时按代码优先级明确为 +2。最新复审后的结果：57 passed；四个相关 Python 源通过 Python 3.8 AST；commands verifier 2 项通过，报告 `artifacts/verify/20261213-130819/report.json`。静音授权属于未修运行代码的 task09 线程，将保持未解决以等待其 owner 修复。

最新复审新增日报凭据与评分测试强度问题。源码确认日报及周报均用 `get_model_gateway(config)` 初始化共享 Magpie URL、凭据、固定模型 `group/artetabot`；`DEEPSEEK_*` 仅为本地兼容变量名，不是额外供应商配置。测试隔离执行两个真实生成函数，验证本机缺省网关、远程 Magpie、旧供应商环境变量缺失、实际请求 URL/认证/模型、空输入不发送以及认证失败重试。评分属性测试新增确定输入样本（来源 +2、长期整理 +3、废物教练 -8、无评分 0），并确认真实延迟回复路径将预期 delta 传至 `apply_favor_change`；帮助双 fallback 测试同时检查菜单标题及具体命令。上述增加后聚焦 suite 为 62 passed in 93.15s。此次编辑尚未重新运行 commands verifier 与 Python 3.8 AST 检查。
