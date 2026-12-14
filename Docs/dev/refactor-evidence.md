# 性能与正确性重构记录

## 验收口径

比较基线为 `f6da0d7`。生产代码按 cloc 2.06 的 code 行统计，包含
`plugins/`、`dashboard/`、`templates/`、`deploy/`、`bot.py` 和两个独立运行的
HTTP bridge 及其共享模块。测试、文档、开发验证脚本和生成产物不计入生产代码。
新增生产文件仍计入，不能通过搬移实现或压行降低数字。

本轮保留现有命令、工具名称和参数、Dashboard 接口与图片回复默认行为。
确认的缺陷修复作为兼容性差异记录。没有部署或改写生产数据。

生成完整证据：

```powershell
python -m pip install pytest==8.3.5 hypothesis==6.113.0 z3-solver==4.13.3.0
python -m pytest tests -q --junitxml=artifacts/refactor/final-tests.xml
python tools/prove_agent_invariants.py
python tools/refactor_audit.py --cloc artifacts/tools/cloc-2.06.exe
python tools/verify_features.py --suite all
```

cloc Windows 二进制使用 AlDanial/cloc 的 v2.06 release 中的
`cloc-2.06.exe`，放到 `artifacts/tools/`，不要提交二进制。
测试与验证报告保留在忽略目录 `artifacts/`；源码和本记录可以重新生成证据。

## 实现与真实边界

- 本地知识检索增加最多 128 项的查询结果缓存；键包含小写主题与输出预算。
  既有 `clear_cache()` 同时清空文件和结果缓存，周报更新仍走此入口。
  随机语料与基线实现做逐字差分，包含空查询、无匹配、同分排序和不同输出预算。
- 热查询收益只表示同一知识库版本下重复查询的本地耗时。
  冷启动、模型、搜索、Vision、图片渲染、QQ 网络与整体吞吐分别是其他成本；
  不把缓存命中倍数表述为机器人端到端提升。
- 串行与并行工具共用校验、观察和进度事件流程。批次按剩余额度截断，
  启动前逐个预留额度；依赖缺失、自依赖、依赖环不会执行对应工具。
- 公共执行入口在调用 handler 前校验 `group_id`。普通用户只能访问当前群，
  私聊不能用参数指定其他群；全局管理员保留跨群能力。
  普通调用和 PendingAction 确认调用都经过该检查，拒绝结果为
  `error` / `group_scope_denied`，并进入既有 trace/audit。
  这个结论只覆盖受控 executor，不声称内部直接调用 handler 也有同一权限门禁。
- 记忆 ID 改为 UUID；查询和删除继续使用 metadata 的群号，旧 ID 无需迁移。
  文档截断先预留两方正文预算；异常长身份字段也不能挤掉 Assistant 部分。
- `/算法` 在回答后写入同一长期记忆模块，保留引用消息内容。
- 极窄或极长图片缩放后每条边至少 1px，最长边不超过 2048px。
  沿用配置的 timeout。后续 Magpie 迁移将主备选择交给 `group/artetabot`，
  应用不再直连 SiliconFlow，参见 `dashboard-provider-configuration.md`。
- 转会意向和不带问号的最近比赛结果查询需要当前事实验证；
  已给出比分的陈述不因本轮规则而被强制查证。
- 日志脱敏支持字典 repr、JSON、单双引号与转义字符。
  周报颜色标记按颜色逐行检查平衡，不以一个合法颜色掩盖另一个未闭合颜色。
- 重复实现收敛到既有 Behavior Policy、足球新闻 storage 和 bridge 环境加载模块。
  对外导入入口保留。部署 bridge 时必须同时包含 `tools/bridge_env.py`。

## 属性测试与历史修复

下表覆盖基线可达历史中 35 个以 `fix` 开头的提交，按当前有效契约归并；
它不是“历史上未记录的所有故障已经穷尽”的声明。源文件结构和依赖类缺陷使用
静态全称检查；输入、状态和并发类缺陷使用生成测试或状态机。
“撤回先于最终消息”的中间实现已被后续提交替代；当前 QQ 主回复不发送进度消息，
延迟回复仍须保留外层球员等级，最终消息不被进度发送或撤回阻塞。

| Commit | 当前有效修复契约 | 属性或结构检查 |
|---|---|---|
| f6da0d7 | 过期登录凭据可以恢复配置页 | `test_dashboard_login_and_config_recovery_with_generated_tokens` |
| c3f309e | 最终回复不依赖进度消息或撤回 | `test_delayed_reply_preserves_level_without_progress_messages` |
| fa4aad8 | 进度消息可清理；顺序服从后续修复 | `test_progress_recall_retries_failures_without_recalling_successes_twice` |
| 8c72c06 | 成功撤回不重复，失败可重试 | `test_progress_recall_retries_failures_without_recalling_successes_twice` |
| 137aed2 | 当前事实选择可用联网工具 | `test_current_football_fact_always_has_available_verification` |
| d6f752a | Bing 重定向恢复目标且不引入私网结果 | `test_bing_redirect_roundtrip_preserves_public_result`, `test_bing_redirect_cannot_introduce_private_result` |
| ebd8086 | 转会意向需要当前事实核验 | `test_current_football_fact_always_has_available_verification` |
| 0e78452 | 富样式回复使用图片传输 | `test_rich_style_reply_requires_image_transport` |
| 2898f9a | 普通 QQ 回复默认输出一张 Cream 图片 | `test_default_qq_reply_always_uses_cream_and_sends_exactly_one_image` |
| d26002f | 样式标签不作为短纯文本直接传输 | `test_rich_style_reply_requires_image_transport`, `test_default_qq_reply_always_uses_cream_and_sends_exactly_one_image` |
| af7f59d | 后台回复保留外层球员等级 | `test_delayed_reply_preserves_level_without_progress_messages` |
| b75c213 | 人设知识作为可选素材 | `test_knowledge_personality_material_remains_optional` |
| d567fff | 普通回复不自动附加 trace 标记 | `test_normal_composition_does_not_add_trace_to_body` |
| c7c9f10 | 中性对话不强制表情 | `test_neutral_chat_never_forces_mood_emoji` |
| 927ee04 | 隐含赛程问题进入当前事实核验 | `test_current_football_fact_always_has_available_verification` |
| 7414b76 | 关闭 HTTP client 的导入与创建保持惰性 | `test_shutdown_imports_agent_client_only_inside_the_hook`, `test_shared_http_client_is_lazy_reused_and_closed_once` |
| 634569e | 工具依赖满足后才能执行 | `test_missing_dependencies_cannot_execute` |
| 4fb0c27 | SQLite 策略消费可串行化且不跨群 | `test_concurrent_policy_consumption_is_serializable` |
| b18ea25 | verifier schema 接受其工具参数 | `test_verifier_schemas_accept_the_arguments_used_by_smoke_tools` |
| 2094363 | 离线 verifier 忽略并恢复真实服务配置 | `test_offline_web_verifier_ignores_and_restores_configured_providers` |
| c94bd0e | 解除静音删除旧键且不影响其他群 | `test_mute_toggle_removes_stale_keys_and_preserves_other_groups` |
| 848c755 | 显式导入 logger | `test_logger_is_explicitly_imported_and_declared_as_a_dependency` |
| b54d45d | 声明 loguru 依赖并可导入 logger | `test_logger_is_explicitly_imported_and_declared_as_a_dependency` |
| a5f0a64 | FinishedException 不触发第二次错误回复 | `test_algorithm_finished_exception_is_never_replied_to_again` |
| c363b5f | 显式提及不漏答，旧搜索有超时 | `test_explicit_bot_mention_cannot_be_filtered_out`, `test_legacy_news_search_enforces_timeout_and_handles_unavailable_sources` |
| 71fb1b6 | 仅完整 sqlite provider 可以替换标准库 | `test_sqlite_monkey_patch_requires_a_complete_provider` |
| 57ebf1a | 延迟回复通过后台任务调度 | `test_chat_schedules_the_delayed_response_as_a_background_task` |
| 8c0ac0e | 周报图片发给实际目标列表 | `test_weekly_publish_targets_and_text_fallback` |
| f435876 | 手动周报只发布到请求群 | `test_manual_weekly_handler_can_only_publish_to_the_requesting_group` |
| d75e486 | 新闻源合并去重，颜色逐行合法 | `test_weekly_sources_merge_deduplicates_and_survives_one_source_failure`, `test_weekly_color_markers_are_balanced_on_each_line` |
| 51d7eb2 | 周报文本回退去除颜色标签 | `test_weekly_publish_targets_and_text_fallback` |
| b78f33c | 生产 Python 源码可被 3.8 语法解析 | `test_all_runtime_python_sources_parse_as_python38` |
| a3355b6 | 知识更新失效缓存，新闻去重，发送可回退 | `test_weekly_cache_invalidation_refreshes_file_contents`, `test_weekly_sources_merge_deduplicates_and_survives_one_source_failure`, `test_weekly_publish_targets_and_text_fallback` |
| 4fd2b29 | 手动日报只发一次结果 | `test_manual_daily_summary_sends_one_result_without_redundant_text` |
| 9e4c0a3 | 普通和命令消息均可进入日报记录 | `test_daily_recorder_keeps_command_and_regular_messages` |

文档中另有不以独立 `fix` 提交记录的修复：Vision 主备顺序与超时、长图边界、
记忆双向正文保留、`/算法` 引用和记忆写入、日志密钥脱敏，分别由对应的
`test_vision_configured_provider_priority_and_timeout`、
`test_vision_downscale_keeps_both_dimensions_positive`、
`test_memory_budget_preserves_both_speakers`、
`test_algorithm_reply_preserves_quoted_context_and_long_term_memory`、
`test_log_sanitization_masks_repr_and_json_quoted_secrets` 覆盖。

常规 profile 为每项最多 200 个样例、每条状态机轨迹最多 100 步；
有限输入空间可能提前穷尽。深度检查使用：

```powershell
$env:HYPOTHESIS_PROFILE = "deep"
python -m pytest tests/test_refactor_properties.py tests/test_refactor_knowledge_properties.py tests/test_historical_properties.py tests/test_chat_historical_properties.py -q
Remove-Item Env:HYPOTHESIS_PROFILE
```

deep profile 最多 2,000 个样例。Hypothesis 在 `.hypothesis/` 保存失败数据库；
最小反例、Junit XML 和旧实现反例见本地测试产物与 witness 测试。
没有以性能 deadline 代替正确性断言。

## 不变量台账与证明边界

`tools/refactor_audit.py` 静态列出涉及群范围、权限、预算、生命周期和不可信输入的
函数候选。候选清单不等于完整不变量发现，更不等于证明。

| 不变量 | 验证方法 | 结论及前提 |
|---|---|---|
| 确认动作最多消费一次且绑定身份、群、工具、原参数 | Z3 初始状态与归纳步骤；PendingAction 状态机；现有并发回归 | 模型已证明；SQLite 事务串行化另以实现测试验证 |
| 普通用户不能通过 executor 指定其他群 | Z3 作用域模型；普通/确认分支生成测试 | 模型已证明；全局管理员显式豁免；不覆盖内部直接调用 |
| 临时策略每次消费减少一轮，永久策略不减 | Z3；SQLite 参考状态机；并发消费 | 模型已证明；只证明显式消费事件，不证明整个应用绝不会重复完成请求 |
| 并行执行不突破调用总预算 | Z3 归纳步骤；真实 runner 生成测试 | 模型已证明；未处理的工具异常与取消仍以回归测试覆盖 |
| 工具在依赖满足前不能执行 | Z3 准入模型；runner 属性测试 | 模型已证明；不是对任意计划自动重排的承诺 |
| 等待确认停止当前运行的后续模型调用 | Z3 停止模型；现有 runtime 回归 | 模型已证明；不证明外部调用者重复使用终态对象的幂等性 |
| 记忆长度受限且保留非空双方正文 | Unicode/长字段生成测试；旧实现 witness | 属性测试覆盖，尚无整体字符串算法形式化证明 |
| 记忆 ID 不再由秒级时间桶决定 | 固定时钟及多次写入生成测试；旧实现 witness | UUID 实用唯一性；不是数学上的绝对无碰撞证明 |
| 动态内容不能伪造 artifact 或权限状态 | 现有结构化 ToolResult/权限回归 | 测试覆盖，尚无全链路形式化证明 |
| Web 抓取不能绕过公网限制 | 重定向生成测试及既有 DNS/重绑定/地址安全回归 | 测试覆盖；不把 URL 字符串模型当成网络系统证明 |
| 不可信日志值不会暴露已识别凭据键的字符串值 | repr/JSON/转义值生成测试 | 当前格式覆盖；不声称任意自然语言日志都可自动识别秘密 |
| 所有内部调用及私聊历史都满足相同隔离模型 | 尚未逐路径证明 | 未验证；不能由 executor 的证明外推 |
| 整个代码库行为与基线严格等价 | 差分、示例及属性回归 | 未证明；模型随机性、第三方服务与上线状态超出离线证据 |

Z3 每项查询有 10 秒上限；`unknown` 和超时按失败处理。报告保存 SMT 条件和
反例。旧并行预算实现的 `budget=1, requested=2` 反例必须被检出。
抽象状态转移模型与实现之间仍依赖生成测试及代码对应关系，不能称为全程序证明。

## 指标与交付限制

2026-12-12 最终本地测量与验证：

- cloc 2.06：基线生产代码 24,243 行，当前 24,206 行，净减少 37 行
  （约 0.153%）；未达到减半目标。未计入用户原有的任务文档删除。
- 五个固定查询各重复 30 轮：缓存命中中位数加速分别为 1,731.58、
  1,301.63、1,723.32、1,785.14、1,301.17 倍，输出与基线逐字一致。
  冷查询中位数加速比为 0.954–1.101，p95 耗时比为 0.895–1.077；
  冷查询没有稳定加速证据。没有测量 QQ 端到端加速。
- 全量 pytest：870 passed，329.31 秒
  （`artifacts/refactor/final-tests.xml`）；随后新增的历史提交台账检查单独通过。
- CPython 3.8.20 新增测试集初次为 52 passed、2 failed：
  失败分别来自测试生成非法环境变量空字符、测试在事件循环外构造异步锁。
  修正测试输入域与构造位置后，两项及台账检查重跑 3 passed
  （`artifacts/refactor/python38.xml`、
  `artifacts/refactor/python38-corrections.xml`）。不是一次全绿的 3.8 全库运行。
- 四项关键属性使用 deep profile（每项最多 2,000 个样例）全部通过，
  见 `artifacts/refactor/deep-tests.xml`。
- Z3：10 项抽象模型证明成立，1 项历史预算反例按预期检出，
  见 `artifacts/refactor/proofs.json`。静态扫描列出 261 个候选函数，
  不表示已证明其中所有不变量。
- Dashboard `npm run build` 通过。离线 verifier 为 42 passed、1 skipped，
  见 `artifacts/verify/20261212-171541/report.json`。
  跳过项缺少 Playwright 自带 Chromium，安装因 TLS 错误失败；
  补充使用现有 Chrome 159.0.8154.58 完成真实 HTML 渲染，
  见 `artifacts/refactor/html-render/report.json` 及同目录 PNG。
- 真实 `bot.py` 入口初始化和所需插件加载通过，
  见 `artifacts/refactor/startup/report.json`；抑制服务循环，未连接 QQ。
  没有进行线上部署或 NapCat 实机验收。

以 `artifacts/refactor/audit.json` 的当前源码 hash、逐文件 cloc 和原始计时为准。
报告明确列出净减量、是否达到 50%、冷热查询分位数以及 35 条修复提交清单。
只有经测试可移除的重复代码才被删除；没有找到支持生产代码净减半且保持功能的证据。
本轮没有测得或宣称 QQ 端到端 100 倍、100 并发吞吐提升或所有隐式不变量已穷尽。

回滚可以还原本轮代码提交；无需数据库迁移或重写 Chroma ID。
测试产生的 SQLite/Chroma 文件保留在 `artifacts/pytest/`，避免 Windows 上
仍被底层库持有的文件句柄干扰退出。生产配置和数据不在该目录。
