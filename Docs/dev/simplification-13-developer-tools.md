# Task 13：开发运维 Agent 工具边界

`read_logs`、`check_config`、`run_verify_suite` 保留注册信息和原 handler，默认不向模型提供 schema，直接执行也拒绝。日常运维使用经过认证的 Dashboard 日志、连通性检查和验证页面。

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
- executor 在建立或消费 PendingAction 前检查；各 handler 在访问日志、环境文件或创建验证服务前再次检查。已有管理员及用户/群/工具匹配、有效期、二次确认和一次消费约束保留，关闭开关不会消费未执行确认。
- 每轮模型调用重新过滤关闭的工具。模型编造工具调用、绕过 schema 或提交旧确认 ID 不能开启开关。
- `mute_member`、`delete_message`、`update_favor` 的注册、权限和确认语义不变。不从 Task06 导入或复制策略框架。

## 发散检查及失败路径

检查了工具注册、上下文类别过滤、强制计划、模型 schema、直接 executor/handler、确认动作、Dashboard 无 Bot 上下文和策略写入链路。开关不依赖 `ENVIRONMENT=dev` 或 `DEBUG`，普通开发环境也默认关闭。`update_config` 继续不存在；可写策略和伪造 `developer_mode` extra 都无法开启开发模式。未改用户事实记忆、runtime 数据、鉴权端点、调度器、普通群管理或生产部署。

`check_config` 继续只读白名单及掩码输出。`read_logs` 限制为 LogsService 列出的 bot/dashboard 审计日志，拒绝路径穿越、其他本地文件及指向目录外的符号链接；返回前再次掩码进程环境中的凭据值、常见 key/token/password/cookie 赋值和 Bearer token，兼顾历史日志。脱敏不是任意日志内容的形式化保密保证，因此开关和管理员确认仍必需。`run_verify_suite` 保留原 suite/case/online/副作用参数及 VerifyService 验证流程，不调用时不创建验证服务。handler 失败由既有 executor 转为只含异常类型的错误，不回传异常细节。

## 验证

```powershell
python -m pytest tests/test_arteta_agent_developer_tools.py tests/test_arteta_agent_registry.py tests/test_arteta_agent_runtime.py tests/test_arteta_agent_provider.py tests/dashboard/test_config_api.py tests/dashboard/test_bot_chat.py tests/dashboard/test_logs_service.py tests/dashboard/test_verify_service.py -q
```

覆盖默认/无效开关、管理员与普通成员、无实时 Bot/事件和模拟上下文、真实 AgentRequest 到 provider schema、模型误调用、确认前关闭/权限撤销/重复执行、轮间关闭、直接 handler 拒绝、脱敏只读、日志文件范围及策略无法复活配置写入。测试全部使用临时 SQLite/环境文件和伪 Bot/provider，无线上消息或真实运维任务。

本轮结果：`309 passed`。同时对本任务 10 个变更 Python 文件运行 `ast.parse(..., feature_version=(3, 8))` 及注解检查，通过；不引入 Python 3.9 内置容器泛型或 Python 3.10 联合注解。既有 registry 测试文件混用 LF/CRLF，保留原行尾，`git -c core.whitespace=cr-at-eol diff --check` 通过。完整 NoneBot/NapCat 启动和 Dashboard 浏览器联调不在此离线回归中；未部署 ECS。与 Task06 的恢复路由及 Task07 capability 分支合并时，保留这三个工具的硬开关和每次执行检查。
