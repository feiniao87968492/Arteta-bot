# Task 13：开发运维 Agent 工具边界

`read_logs`、`check_config`、`run_verify_suite` 保留注册信息和开发模式下的受控入口，默认不向模型提供 schema，直接执行也拒绝。日常运维使用经过认证的 Dashboard 日志、连通性检查和验证页面。

## 服务端配置

唯一开关是 Bot 进程环境变量 `ARTETA_AGENT_DEVELOPER_MODE=true`（大小写不敏感，忽略两端空白；缺省、false、1、yes 或其他值均关闭）。例如本地调试启动：

```powershell
$env:ARTETA_AGENT_DEVELOPER_MODE = "true"
python bot.py
```

这是服务端硬边界，不是 Behavior Policy，不新增 JSON/SQLite 偏好。不加入 Dashboard 可编辑配置白名单，也不从模型参数或 `ctx.extra` 读取开关。仅写入 `.env.dev` 或 NoneBot 配置对象不等于设置进程环境变量。启动器、Supervisor 等需显式传入进程环境，修改启动环境后重启 Bot 才能改变已运行进程；进程内环境变更则在下一次 schema/执行校验即时生效。关闭后，新请求及已有确认动作均不得执行；重新开启后从下一请求恢复工具暴露。

## 收敛与调用链

- 纯模块 `developer_tools.py` 统一开关、三个精确工具名及准入判断，无 NoneBot matcher/driver 初始化。
- schema 构建缺少 ToolContext 时关闭这三个工具。`AgentRequest → runtime → planner → provider` 显式传递可信 ToolContext，仍尊重原上下文类别过滤和群工具禁用。
- 允许条件为开发模式、`ctx.is_admin`、非空 Bot 和事件，且不是 `public_information_only` 或 `dashboard_simulation` 上下文。事件 user_id 必须与上下文一致；群事件还必须有匹配的 group_id，私聊只允许无群事件及空/private 上下文。确认前更换事件或上下文用户/群会拒绝。当前基线没有可复用的纯身份 helper，因此仅在本门禁中比较现有字段，不新增认证系统。无 Bot/事件的 Dashboard 模拟即便误标管理员也拒绝。Task07 的完整 capability 框架仍由对应任务负责，本任务不创建替代框架。
- executor 在建立或消费 PendingAction 前检查；各 handler 在访问日志、环境文件或创建验证服务前再次检查。已有管理员及用户/群/工具匹配、有效期、二次确认和一次消费约束保留。在 executor 门禁前关闭开关，确认仍然保留；若已消费确认后、handler 最终门禁前关闭，则拒绝业务操作且不恢复已消费动作，需要重新请求确认。未知或可能已经产生副作用的失败同样不能重放确认，本任务不复制 Task02 的 receipt 框架。已通过最终门禁并开始的操作不会被环境切换强行回滚。
- 模型回调支持显式 `tool_context` 参数和 `**kwargs` 包装器。签名检查遇到 ValueError/TypeError 时尝试实例的 `__call__` 签名；两者均不可检查时沿用旧回调参数，不重试模型请求。此时无上下文的下游 schema 仍然拒绝暴露运维工具；可检查的包装器和 provider 链路正常传递可信上下文。
- 每轮模型调用重新过滤关闭的工具。模型编造工具调用、绕过 schema 或提交旧确认 ID 不能开启开关。
- `mute_member`、`delete_message`、`update_favor` 的注册、权限和确认语义不变。不从 Task06 导入或复制策略框架。

## 发散检查及失败路径

检查了工具注册、上下文类别过滤、强制计划、模型 schema、直接 executor/handler、确认动作、Dashboard 无 Bot 上下文和策略写入链路。开关不依赖 `ENVIRONMENT=dev` 或 `DEBUG`，普通开发环境也默认关闭。`update_config` 继续不存在；可写策略和伪造 `developer_mode` extra 都无法开启开发模式。未改用户事实记忆、runtime 数据、鉴权端点、调度器、普通群管理或生产部署。

`check_config` 继续只读白名单及掩码输出。`read_logs` 保留原 bot/dashboard 审计日志文件名前缀白名单，但只接受日志目录内的普通文件名；拒绝路径穿越、其他本地文件、Windows 数据流、目录内外符号链接和 reparse point。读取通过一次打开并校验身份的文件描述符完成，不再用 LogsService 校验路径后按名称重开。Unix 使用目录 fd、O_NOFOLLOW 和 fstat；Windows 使用 CreateFileW 的 OPEN_REPARSE_POINT，持有不共享删除权限的目录/文件句柄并比较 lstat/fstat 身份，不能验证则拒绝。无新增第三方依赖。

日志 I/O、脱敏和本次读取的 audit 写入在线程池运行，最多读取尾部 128 KiB、返回 500 行；截断时丢弃首个不完整行，巨大单行可能没有可返回内容。executor 的 timeout 可结束等待；后台已经开始的有界只读任务可能继续结束，不支持强行终止系统调用。不存在加载整个无限增长日志的路径。

返回前按长度从长到短掩码进程环境中的凭据、cookie、DATABASE_URL 等敏感值；兼顾历史 key/token/password/cookie/credentials/DATABASE_URL 赋值、Basic/Digest/其他 Authorization 与 Proxy-Authorization、Cookie/Set-Cookie 头和 URL userinfo。头字段会保守掩码其整行剩余内容。脱敏不是任意自由文本、编码或未知凭据格式的形式化保密保证，因此硬开关、管理员及二次确认仍必需。`run_verify_suite` 保留原 suite/case/online/副作用参数及 VerifyService 验证流程，不调用时不创建验证服务。handler 失败由既有 executor 转为只含异常类型的错误，不回传异常细节。

## 验证

```powershell
python -m pytest tests/test_arteta_agent_developer_tools.py tests/test_arteta_agent_registry.py tests/test_arteta_agent_runtime.py tests/test_arteta_agent_provider.py tests/test_verify_features.py tests/dashboard/test_config_api.py tests/dashboard/test_bot_chat.py tests/dashboard/test_logs_service.py tests/dashboard/test_verify_service.py -q
python tools/verify_features.py --suite agent_registry --suite agent_permissions --output-dir artifacts/task13-verifier/results
```

覆盖默认/无效开关、管理员与普通成员、无实时 Bot/事件和模拟上下文、真实 AgentRequest 到 provider schema、模型误调用、确认前关闭/权限撤销/重复执行、轮间关闭、直接 handler 拒绝、脱敏只读、日志文件范围及策略无法复活配置写入。测试全部使用临时 SQLite/环境文件和伪 Bot/provider，无线上消息或真实运维任务。

复审新增测试覆盖重叠密钥、历史授权头/cookie/数据库 URL、路径校验后文件/链接替换、非普通文件/reparse 和不可验证身份、有界尾读、线程隔离、回调签名与真实 provider schema、最终门禁晚撤权及已消费确认的原始 SQLite 行不存在。策略测试明确设置临时 Behavior/UI/tool 文件，并分别覆盖 JSON 与临时 SQLite 存储；检查工作区 config 仅有三个受版本控制的原文件，没有本任务遗留策略文件需要删除。

实际 `phase5_admin_tools` verifier 使用无 QQ 方法的假 Bot、匹配事件及独立 env/audit/pending/policy 路径，验证默认关闭时 schema、executor 和直接 handler 的拒绝，再验证开发管理员的只读配置和 audit；不启动真实 verify job。进程环境在 case 结束恢复，另有测试验证。整个 verifier 命令运行时也将 Behavior/UI/tool 路径指向 `artifacts/task13-verifier/`，不触碰运行时策略。

本轮聚焦回归 339 passed（15.60s），实际两组 verifier 共 14 passed、0 failed；13 个变更 Python 文件通过 3.8 grammar/annotation 检查，行尾检查通过。完整命令和本机证据路径记录于协调器的 result-13.json。此前基线聚焦回归为 309 passed。Python 3.8 检查采用主机 Python 的 `ast.parse(..., feature_version=(3, 8))` 及注解检查，不等于原生 Python 3.8 或 Linux 运行验证。Windows 文件句柄路径在本机执行，Unix 分支依赖系统 O_NOFOLLOW/dirfd；不支持时拒绝。`git -c core.whitespace=cr-at-eol diff --check` 检查行尾。完整 NoneBot/NapCat 启动和 Dashboard 浏览器联调不在此离线回归中；未部署 ECS。与 Task06 的恢复路由及 Task07 capability 分支合并时，保留这三个工具的硬开关和每次执行检查；共享 verifier 的变更仅限本任务 phase5 case。
