# 任务 03：理科工具入口收敛

## 设计前检查与本轮范围

- 相邻能力：数学、物理、算法、代码和综合理科需要保留各自学科上下文；编程语言是独立可选参数，不能拼入学科枚举。
- 重复来源：四个注册工具原本已经共用 `call_algo_llm`，但工具 schema、路由关键词、计划器白名单、进度文案和 verifier 各自维护工具名。
- 安全边界：继续使用 `safe_write` 内容生成权限与中央 executor 的参数校验、工具停用、公共信息入口限制、超时、审计和脱敏 trace。题目、引用和图片描述只进入用户消息。
- 失败与旧入口：空题目提示、原始消息 fallback、引用文字和图片识别结果、模型异常及超时仍走同一实现；`/算法` 及全部别名和记忆写入链路保持兼容。
- 本轮收敛：统一注册、学科识别、计划和消费端工具名；删除无调用方的数学/代码包装，保留命令入口仍引用的算法内部适配。无需新策略、配置、依赖或数据库迁移。
- 暂缓：识图 API、渲染器、Web/Dashboard 后端、学科专用供应商、命令解析重构；这些不属于本任务。

## 行为与实现

唯一对模型公开的理科工具：

```text
solve_science_question(
    question="",
    subject="general",
    language=""
)
```

`subject` 只接受 `general/physics/math/algorithm/code`，由 JSON Schema 枚举约束，处理器也拒绝无效学科；`language` 独立传递。
题目为空时使用当前原始消息，继续附加 `ToolContext.reply_text` 和 `image_analysis`；
完全没有题目内容时直接提示补充，不调用模型。生成结果只返回文本，不直接发送 QQ 消息。

`routing/contextual_tools.py::science_subject_for_text` 是学科判定唯一来源。
`heuristic_router.py` 根据它构造带 `question/subject` 的 `solve_science_question` 必需调用，
`plan_builder.py` 保留单工具直接回答约束。模型可见性复用相同判定，避免两份关键词表漂移。
明确数学符号和综合题意也走统一入口；普通 `1-0`、`2:1`、`3比0` 及“赢几个”的比分聊天不强制或暴露理科工具；
美元金额中的单个 `$` 不作为公式定界符，避免统一判定后把比分及奖金聊天升级为必需解题；
“计算 1-0 等于多少”仍进入 `math`。

`solve_algorithm_problem` 仅作为未注册的内部适配，由现有 `handle_algo` 调用：
其默认 `algorithm` 学科与旧命令行为一致，仍能解答数学、物理和代码。
`/算法`、`/代码`、`/leetcode`、`/战术演练`、`/算法题`、`/amath`、`/物理`、`/数学`、`/计算`
继续保留。该适配无独立实现，不出现在 schema、计划器白名单或模型 prompt 中。
`solve_math_question` 和 `solve_code_question` 的注册及包装已删除。

进度文案和最终综合场景只识别统一工具名，内部 trace 继续只记录参数键，不记录题目或图片正文。
verifier 的既有 case 名称保留，以兼容已有命令；断言改为统一工具及 `subject=math`，
注册检查还验证唯一 science 工具、学科枚举和语言参数。

## 验证

新增 `tests/test_arteta_agent_science.py` 覆盖：

- 唯一注册及模型 schema、五种学科、可选语言、默认学科和题目 fallback。
- 五类必需工具的直接回答、脱敏 trace、引用文字及图片识别上下文。
- 非法学科/参数、跨群/管理员字段注入、旧工具名调用拒绝、公共信息入口拒绝、停用策略。
- 模型异常、超时取消和必需工具失败的可见错误，避免静默换用另一条解题链路。
- 普通比分隐藏 schema 和不执行工具，明确算式继续进入数学。
- 全部九个命令入口/别名，经 reply segment 和 `event.reply` 两条路径保留引用图片及长期记忆写入。

执行记录：

```text
python -m pytest tests/test_arteta_agent_science.py tests/test_arteta_agent_routing.py tests/test_arteta_agent_planning.py tests/test_arteta_agent_progress_formatter.py tests/test_arteta_agent_runtime.py tests/test_arteta_agent_runtime_progress.py -q
python -m pytest tests/test_arteta_agent_registry.py -q
python -m pytest tests/test_arteta_chat_vision.py tests/test_chat_historical_properties.py::test_algorithm_reply_preserves_quoted_context_and_long_term_memory -q
python tools/verify_features.py --suite agent_registry --case phase3_safe_write_tools --suite agent_loop --case forces_math_tool --case does_not_expose_math_tool_for_scoreline_chat --json-only
```

最终合并运行上述 pytest 范围为 **352 passed**；verifier 三个 case 为 **3 passed、0 failed、0 skipped**。
结果和最终 head 另见主工作区任务交接 `artifacts/simplification-20261213/result-03.json`。
所有修改的 Python 文件使用 Python 3.8 grammar AST 检查，同时拒绝内置泛型类型注解和 PEP 604 联合类型注解。
未启动真实 QQ Bot、调用付费模型或部署 ECS；渲染输出仅用测试桩验证命令链路。

## 协调与兼容注意

共享文件仅调整 science 名称或断言：`prompts.py`、`planning/plan_builder.py`、
`runtime/runner.py`、`progress/formatter.py`、`tests/test_arteta_agent_registry.py` 和 `tools/verify_features.py`；
与其它精简任务合并时需保留各自非 science 改动，尤其注册表与 verifier 的并行修改。

外部调用方如仍显式请求旧注册工具名，必须改用新工具及学科参数；executor 会拒绝旧工具名，
不会提供绕过权限的隐藏注册。既有针对旧工具名的临时停用策略不自动迁移为整个 science 工具停用，
避免扩大用户原来的作用范围；以后停用请针对 `solve_science_question`。本轮未改写用户运行时策略数据。
回滚只需 revert 本任务提交，既有命令、数据和配置无迁移负担。
