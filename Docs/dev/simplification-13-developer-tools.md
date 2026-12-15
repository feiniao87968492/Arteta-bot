# Task 13：开发运维 Agent 工具边界

## PR13 final review: signing-key lifecycle

This section supersedes the historical process-local fallback behavior below.
All Dashboard JWT signing and verification now require an explicitly configured
`DASHBOARD_SECRET_KEY` that passes the existing generated-secret validation.
Missing keys return 503 even when `DASHBOARD_HOST` is unset or loopback: an ASGI
application cannot reliably infer the effective Uvicorn bind address, worker
count, or reverse-proxy exposure from that setting. Requiring the key uniformly
prevents independently generated worker keys and invalid sessions after restart.
`start_dashboard.ps1` already passes its generated session key to reload children;
production and multi-worker launchers must retain the same protected key across
workers and restarts. No new environment variable, policy write, or deployment
change is introduced. Health remains available when authentication is unconfigured.

Tests cover missing keys for unset, loopback and external host settings, weak-key
denial, login/API behavior, and tokens issued and verified by independent Python
processes with the same explicit key. Existing metadata short-read/report error
repairs are retained. The subprocess audit remains list-argv with `shell=False`;
request values cannot select an executable or repository script. Shared-helper
relocation is deferred: supported Dashboard deployments include this repository's
pure Agent helper modules, and splitting their package is outside this correctness
repair. No NoneBot matcher initialization is added to Dashboard imports.

Closeout validation: Dashboard plus Agent developer-tools/registry/verifier tests
reported `715 passed, 14 skipped, 1 failed`. The remaining failure is the existing
`test_dashboard_frontend_runtime_auth_and_config_recovery`: its fetch stub omits
the successful response's `ok` field, so the current API client rejects it before
saving a token. Neither that harness nor the API client is changed in this repair;
the same failure is documented in the earlier review notes below. VerifyPage's
10 Node tests, LogsPage's 2 Node tests, Vite production build, both isolated
`phase5_admin_tools` verifier cases, Python 3.8 grammar checks on 12 changed Python
files, and whitespace checks pass. The pytest environment provides an ephemeral
explicit signing key and restores the original environment on exit; negative
key tests still clear or replace it explicitly. No production Bot startup, QQ
effects, merge or deployment was performed.

## 8b31421 后复审

未配置 Dashboard 签名密钥的非公网开发进程使用进程内随机临时密钥，密码登录仍可用，公开的旧开发密钥不能伪造会话。显式设置旧开发密钥会被拒绝。重启或不同 worker 不共享临时会话；部署、多 worker 和 Verify 运维入口仍须设置独立生成的持久 `DASHBOARD_SECRET_KEY`。不新增可写策略授权。

Verify 将过大整数时间戳作为无效数据处理：创建时间无效的任务不进入列表和最新报告候选；终态时间无效则保持 unknown/uncompleted，不能因此回收。配置读取消失/权限错误采用已有聊天与 Vision gateway fallback，Overview 继续返回其他摘要并给出脱敏配置不可用提示。POSIX 输出打开失败和最终撤权测试改在跨平台 `create_artifact_file` 边界注入，避免只 patch `builtins.open` 漏掉 dirfd 路径。

小日志无需修改生产实现：`offset > 0 and os.read(...)` 的短路求值已保证零偏移时不消耗探测字节；新增空文件、单字节、短日志和恰好上限的实际读取断言。

受支持 ECS 配置中 Bot 和 Dashboard 均以 `arteta` 账号运行（`deploy/deploy_ecs.sh` 的 BOT_USER 和两个 Supervisor user）。同 UID 多进程发现已有实际子进程测试；私有 `0700/0600` 是运维报告保密边界。本轮不增加不同 Unix 账号共享组/ACL 功能。运维日志和环境路径须由部署者置于本机受控文件系统；无法通过 Python 跨平台路径检查证明任意挂载永不阻塞，线程也不能安全终止内核阻塞调用。保留槽直到真正完成，远程挂载可用性限制仍需中央处置，不声称已消除。

本轮完整 Agent/Verify 与相邻认证/配置选择：896 passed、5 skipped，35.38s；VerifyPage 实际异步组件 7 passed；隔离 `agent_registry`/`agent_permissions` verifier 14 passed；完整 PR 34 个 Python 文件通过 Python 3.8 grammar/annotation 静态检查。跳过项含本机不支持的 POSIX 行为，没有宣称原生 Python 3.8/Linux 验证。首轮 4 个测试失败已修正并包含于最终完整选择，旧结果不替代最终证据。没有运行实际线上运维任务或 QQ 动作。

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

`check_config` 继续只读白名单及掩码输出，序列化前逐项清理值中的 URL userinfo 和已知凭据，保持返回 JSON 可解析。`read_logs` 保留原 bot/dashboard 审计日志文件名前缀白名单，但只接受日志目录内的普通文件名；拒绝路径穿越、其他本地文件、Windows 数据流、目录内外符号链接和 reparse point，并在打开后的 fd 上拒绝链接数不为 1 的文件。读取通过一次打开并校验身份的文件描述符完成，不再用 LogsService 校验路径后按名称重开。Unix 使用目录 fd、O_NOFOLLOW 和 fstat；Windows 使用 CreateFileW 的 OPEN_REPARSE_POINT，持有不共享删除权限的目录/文件句柄并比较 lstat/fstat 身份，不能验证则拒绝。原生 Windows 测试在持有目录句柄时从另一个 Python 进程真实尝试重命名目录，系统拒绝替换；没有为未经证实的直接目录替换场景引入 NT 内核 API 包装。无新增第三方依赖。

日志 I/O、脱敏和本次读取的 audit 写入在线程池运行，以已打开 fd 的 fstat EOF 为本次读取上界，最多读取尾部 128 KiB，另读前一个字节判断行边界，返回最多 500 行。仅在截断起点位于行中间时丢弃该不完整行；恰好从完整行开始时保留。EOF 观察之后的新追加内容留给下一次请求，包括原文件为空的情况；不为不断追加的日志无限重试，也不声称提供并发写入下的原子文件快照。巨大单行可能没有可返回内容。executor 的 timeout 可结束等待；后台已经开始的有界只读任务可能继续结束，不支持强行终止系统调用。不存在加载整个无限增长日志的路径。

返回前按长度从长到短掩码进程环境中的凭据、cookie、DATABASE_URL 等敏感值；兼顾历史 key/token/password/cookie/credentials/DATABASE_URL 赋值、Basic/Digest/其他 Authorization 与 Proxy-Authorization、Cookie/Set-Cookie 头和 URL userinfo。头字段会保守掩码其整行剩余内容。脱敏不是任意自由文本、编码或未知凭据格式的形式化保密保证，因此硬开关、管理员及二次确认仍必需。`run_verify_suite` 保留原 suite/case/online/副作用参数及 VerifyService 验证流程，不调用时不创建验证服务。handler 失败由既有 executor 转为只含异常类型的错误，不回传异常细节。

验证任务通过现有 VerifyService 收敛到共享文件产物：`artifacts/verify/<时间戳-UUID>/` 保存有界 `run.json` 元数据、独立 `output.log`、原子写入的退出结果 `result.json` 及 `reports/<时间戳>/report.json`。启动器将 runner 输出重定向文件；runner 主动持续排空子进程的合并 stdout/stderr，仅保存前 2 MiB，超限后继续排空以避免管道阻塞，并在输出和结果中明确标记 `output_truncated`。真实退出码保留。不依赖某个 Agent 调用实例中的 Popen map。Bot 和 Dashboard 必须共享同一仓库产物目录及文件权限；新服务实例可通过现有认证 events 路由读取同一 run ID 的保留输出与最终退出码。没有新增 API、队列或数据库。

任务成功创建子进程后，Agent handler 和 Verify API 的审计写入失败不改变已经启动的事实：仍返回真实 run ID，分别附带 `audit_status=failed` 文本或 JSON 状态及审计未保存警告，仅在日志记录异常类型，不回传异常细节、不自动重启、不恢复已消费确认。调用方应查看原任务。已知的输出文件打开/系统 Popen 启动失败写入终态 `failed_to_start`，只保存异常类型；无法判定是否产生子进程的异常仍为 `uncompleted`，不能宣称启动失败或自动重试。成功 Popen 后父进程关闭输出句柄失败也不把任务改为启动失败。

新产物带 `owner=arteta-verify-v1`。每次显式启动前只回收该标记、相同 run ID 和有效完成结果均经验证的本服务产物：完成超过 7 天或超出最新 20 个完成任务的目录；未完成任务、旧格式和未标记目录保留，不清理用户运行时数据。递归删除前验证绝对路径位于 runs root 的直接子目录，并拒绝符号链接/reparse 子树。达到 100 个现存目录或累计文件大小 256 MiB 时拒绝新启动，提示管理员归档完成任务；不会为了额度删除未知或仍活动的任务。此启动前额度与完成产物保留不是并发进程的硬磁盘配额，不会强杀运行中的验证任务；报告/测试产物仍由既有 verifier 生成。

`latest_report` 按新任务的 `created_at` 元数据或旧目录时间戳排序，不按完成写入 mtime；逐个有界读取最多 16 MiB，跳过仍写入、格式无效或过大的报告并回退有效旧报告，原文件保留供诊断。日志目录校验从文件系统根（Windows 驱动器/UNC anchor，Unix `/`）逐组件验证到配置目录：Unix 使用 nofollow/dirfd，Windows 持有每一级无共享删除权限的普通目录句柄，拒绝任一 symlink/reparse 祖先，而非只检查最后一级。文件系统根及操作系统命名空间由主机管理员控制。

`/api/verify` 的启动、事件流和报告路由使用窄范围的 `require_verified_ops_auth`：复用 `require_verified_auth` 验证真实登录 Bearer token，并要求进程已显式配置非默认 `DASHBOARD_SECRET_KEY`。即使 `DASHBOARD_PUBLIC=false`，缺失密钥或使用内置开发密钥的有效 token 也会返回 503，且不访问服务或创建子进程；缺失/伪造/无效认证仍拒绝。普通本地开发的其他路由和登录的既有 fallback 不变。启动任务另先检查 `DASHBOARD_READONLY`，只读时在调用服务、创建子进程或写审计前返回 403；显式密钥下持有效 token 的只读用户仍可查看报告及输出。测试实际调用 login 并签发内置密钥伪造 token，证明 PUBLIC=false 也不能访问敏感接口。

本地验证运维也需在启动 API 的同一 PowerShell 中设置 `$env:DASHBOARD_ADMIN_PASSWORD='<strong-admin-password>'` 和 `$env:DASHBOARD_SECRET_KEY='<long-random-secret>'`，然后启动 uvicorn；生产服务在其进程环境中配置同名值。仅把值写进未被加载的 `.env` 文件不会设置 `os.environ`。不提交真实密码/密钥。`/api/overview` 保留 `latest_report: null` 字段但完全不加载验证报告；报告只通过受上述边界保护的 Verify Center 获取，不扩大为全局认证重构。真实缺失、内置密钥伪造和有效登录请求均验证 Overview 不读取/返回报告。

`check_config` 在序列化前保留每一项的键名作脱敏上下文，COOKIE、CREDENTIAL、AUTHORIZATION 以及既有 KEY/TOKEN/SECRET/PASSWORD/DATABASE_URL 字段均完整替换为 `<masked>`，空值仍为空。非敏感字段的 URL userinfo 和已知运行时秘密继续使用现有脱敏器处理，返回 JSON 保持可解析，不回写源文件。

`run.json` 打开、写入或关闭发生已知的子进程创建前失败时，只清理本次新建的不完整目录：验证其绝对路径是 runs root 的直接子目录、与创建时目录身份一致、非链接/reparse，且仅允许单链接普通 `run.json`。意外文件、身份不符或无法验证时保留证据并记录异常类型，不递归清理不确定数据。重复注入元数据失败不会占满任务容量或产生子进程。已启动任务或未知启动结果继续保留原有收据语义。完成任务回收中的 `FileNotFoundError` 单独容忍，允许另一个进程已删除同一完成候选；其余链接/所有权验证不放宽，不新增分布式锁。

元数据读取限制为 64 KiB，suite/case 数量和 case 长度也有限制。事件流单次最多持续 300 秒，输出行按最多 64 Ki 字符分段；超时只提示重新连接，不终止任务、不伪造完成。VerifyPage 保留原 run ID 并提供“重新连接输出”，重连先清空旧视图，再从同一文件开头读取，避免界面重复堆积；不再次 POST。实际 apiPost/VerifyPage 没有自动重试启动请求；显式再次点击“开始验证”表示一个新任务，不新增持久化幂等平台。尚未写入完成结果的状态是 `uncompleted`，并不证明进程仍存活；宿主/runner 被强制终止时可能保持此状态。正常非零退出和子程序启动失败分别保留真实退出码或异常类型。产物属于原有运维验证文件，不修改用户数据库或新建偏好存储。

## 验证

```powershell
python -m pytest tests/test_arteta_agent_developer_tools.py tests/test_arteta_agent_registry.py tests/test_arteta_agent_runtime.py tests/test_arteta_agent_provider.py tests/test_verify_features.py tests/dashboard/test_config_api.py tests/dashboard/test_bot_chat.py tests/dashboard/test_logs_service.py tests/dashboard/test_verify_service.py tests/dashboard/test_verify_api.py -q
python tools/verify_features.py --suite agent_registry --suite agent_permissions --output-dir artifacts/task13-verifier/results
node --test dashboard/web/tests/verify-page.test.cjs
```

覆盖默认/无效开关、管理员与普通成员、无实时 Bot/事件和模拟上下文、真实 AgentRequest 到 provider schema、模型误调用、确认前关闭/权限撤销/重复执行、轮间关闭、直接 handler 拒绝、脱敏只读、日志文件范围及策略无法复活配置写入。测试全部使用临时 SQLite/环境文件和伪 Bot/provider，无线上消息或真实运维任务。

复审新增测试覆盖重叠密钥、历史授权头/cookie/数据库 URL、路径校验后文件/链接替换、非普通文件/reparse 和不可验证身份、有界尾读、线程隔离、回调签名与真实 provider schema、最终门禁晚撤权及已消费确认的原始 SQLite 行不存在。策略测试明确设置临时 Behavior/UI/tool 文件，并分别覆盖 JSON 与临时 SQLite 存储；检查工作区 config 仅有三个受版本控制的原文件，没有本任务遗留策略文件需要删除。

实际 `phase5_admin_tools` verifier 使用无 QQ 方法的假 Bot、匹配事件及独立 env/audit/pending/policy 路径，验证默认关闭时 schema、executor 和直接 handler 的拒绝，再验证开发管理员的只读配置和 audit；不启动真实 verify job。进程环境在 case 结束恢复，另有测试验证。整个 verifier 命令运行时也将 Behavior/UI/tool 路径指向 `artifacts/task13-verifier/`，不触碰运行时策略。

前轮完整聚焦回归 365 passed（14.53s），实际两组 verifier 共 14 passed、0 failed。本轮保留这些用例并新增直接 handler/API 审计失败后单次启动与跨实例发现、已知启动失败终态、未知结果不重放、成功启动后关闭失败、超限输出继续排空及真实退出码、仅已验证完成产物回收、容量拒绝、报告创建顺序/部分写入/有界旧报告回退，以及父目录链接拒绝。前端以真实组件编译后的异步事件回调配合 hook/fetch 测试桩，覆盖流超时和网络断开后同 ID 重连、无第二次 POST、清空旧视图。测试仅启动临时注入子程序，不执行真实运维 suite。实际 suite/case 参数在固定 Python/仓库脚本 argv 中传递且 shell=False，包含 shell 元字符的 case 按字面量到达注入子程序；内部 runner 不对外开放任意命令入口。

本轮前端异步流程测试 2 passed，Vite production build 和 VerifyPage 单文件及依赖的 TypeScript 检查通过，实际两组 verifier 仍为 14 passed、0 failed。全站 TypeScript 检查在未改且与 origin/main 相同的 `DocsPage.tsx:56` 遇到既有 TS2345（marked 返回 string 或 Promise<string>），不扩散修复。聚焦 pytest 保留前轮全部 365 项并新增 17 项；最终命令及结果写入 result-13.json。runner 已启动子进程后若遇到无法判定完成的输出读取/等待异常，只记录异常类型并保留未完成状态，不伪造 `failed_to_start` 或重试启动。

完整命令、Python 3.8 静态检查及本机证据路径记录于协调器的 result-13.json；前轮聚焦基线为 339 passed。Python 3.8 检查采用主机 Python 的 `ast.parse(..., feature_version=(3, 8))` 及注解检查，不等于原生 Python 3.8 或 Linux 运行验证。Windows 文件句柄路径在本机执行，Unix 分支依赖系统 O_NOFOLLOW/dirfd；不支持时拒绝。`git -c core.whitespace=cr-at-eol diff --check` 检查行尾。完整 NoneBot/NapCat 启动和 Dashboard 浏览器联调不在此离线回归中；未部署 ECS。与 Task06 的恢复路由及 Task07 capability 分支合并时，保留这三个工具的硬开关和每次执行检查；共享 verifier 的变更仅限本任务 phase5 case。

ad0bd155 后本轮六条评审处理的最终回归为 **429 passed in 17.56s**：保留此前 382 项，加上 PUBLIC=false 内置密钥伪造与真实登录拒绝、显式签名密钥下伪造拒绝、Overview 缺失/伪造/有效认证均不读取报告、七类不在进程环境中的不透明凭据键脱敏、三类重复元数据失败零子进程/零容量占用、安全清理拒绝及已完成候选并发消失测试，并扩展认证/配置/Overview/电源相关回归。首次聚焦运行的 137 passed/1 failed 是既有测试仍断言部分星号脱敏；已改为解析 JSON 后断言整个敏感值为 `<masked>`，再运行上述完整选择通过。

实际 verifier 两组共 **14 passed、0 failed**，报告为 `artifacts/task13-verifier/results/20261213-183401/report.json`；真实组件异步重连测试 **2 passed**；完整 PR 的 **21 个 Python 文件**通过 Python 3.8 AST/注解检查。前端组件本轮未改，不重复安装依赖。动态 subprocess 审计仍以实际 argv 来源和字面量测试答复：服务使用固定 Python/仓库 verifier、允许的 suite、有界 case 和服务器产物目录，内部 runner 使用 shell=False；不做会破坏 Python/Windows argv 的 shlex 转义，不全局关闭扫描，也不将审计回复/线程解决宣称为机器人批准。

## 86f9457 后复审：产物、取消和失败证据

敏感 Verify 接口进一步要求显式签名密钥至少 32 UTF-8 字节，拒绝内置值、明显重复的低多样性值及已知 change-me 占位值。长度/简单拒绝规则不能证明熵；操作者应使用 `python -c "import secrets; print(secrets.token_urlsafe(32))"` 生成独立随机密钥并通过 API 进程环境配置，勿提交实际值。普通本地登录保持原行为，弱密钥签发的有效 token 访问三个敏感接口仍会得到 503，且零服务调用。测试从真实登录路由获取 token，而非只断言依赖函数。

`verify_artifacts.py` 复用现有纯日志文件句柄验证，不添加系统调用框架。元数据、输出和新/旧报告读取均要求受信产物根之内的路径，逐级持有目录句柄，拒绝符号链接、reparse、非普通文件及多硬链接；验证已打开文件身份再有界读取。回收只针对先前核验 owner/完成收据的候选，持有其目录后再核验创建时身份和 owner/完成信息；先验证整个子树，再通过 Unix dirfd 或 Windows 已持有目录中的路径删除。Windows 目录句柄不共享删除，原生测试证明验证/删除期间无法重命名替换该目录。关闭子目录句柄后的最终 rmdir 只删除空目录，不递归跟随替换路径；身份不符或非空则拒绝。异常/未知文件和活动任务不作为回收候选。部署者仍须限制产物目录写权限；这些检查不授权任意本机文件读取。

元数据发布前进程崩溃留下的空 UUID 目录不会被猜测为“已死亡任务”或被删除。它们只从运行数量上限中排除，仍受独立的 10000 个产物条目总上限约束；非空未归属目录仍占用运行容量，所有文件大小仍计入 256 MiB 磁盘上限。条目耗尽会明确要求检查不完整产物，不无限创建、清理或隐藏旧数据。

已知 output-open/Popen 失败若写出终态收据，服务仍返回真实 run ID，实际 Agent handler 明示“启动失败，保留检查 ID”，Verify POST 返回 `status=failed_to_start`，可通过原事件流检查。审计记录该状态，不再声称启动成功；审计失败仍保留 ID 和独立 `audit_status=failed`。正常提交文案为“已提交验证任务”，不能据此推断任务完成。完成收据在 create/write/fsync/replace 任一环节失败时，runner 记录仅含异常类型的“terminal receipt unavailable / reconcile manually / do not replay”诊断，移除本次已创建的临时收据（若可行），不伪造成功或重新启动子进程。Dashboard 无收据时保留 `uncompleted` 和“可能活动或结果未知”的诊断；无法写入的文件系统不能保证持久化终态，输出也可能无法落盘，需人工核实原任务后协调恢复。不能仅按目录年龄/PID 推断完成并回收，也不新增另一套收据存储或自动重放。

三个已注册运维 handler 的阻塞 IO 使用一个专用工作线程、一个非阻塞准入槽，没有等待队列；忙时拒绝新的运维操作。同步 `check_config`/`run_verify_suite` API 保留为兼容入口，仍执行硬门禁。异步调用取消/超时设置该调用的线程安全取消标记，槽位直到后台操作真正结束才释放；不能承诺 Python 线程被撤销。Verify 在扫描后创建目录前，以及打开输出后紧贴 Popen 前，重查取消标记、进程开发开关、实时管理员及 actor/group 绑定。扫描阻塞期间取消/关开关/换 actor/group 后释放扫描均零 Popen；打开输出时撤权亦零 Popen。若 Popen 已经执行，后续超时不撤销已消费确认，不自动重放，真实 ID/输出可由新服务实例发现。实际确认执行超时测试使用一个临时注入子程序，确认原 SQLite action 已消费、重复使用不能再启动，最终真实退出码仍可检查；不运行线上运维任务。

启动授权与取消通过同一把短时线程锁竞争：取消先完成则最终 claim 拒绝且不会调用 Popen；claim 先完成则不能声称后续取消阻止启动。实际 run ID 在可能阻塞的 Popen 之前写入请求状态，executor 超时时返回该 ID 与检查/禁止自动重放提示。Dashboard 在 POST 响应丢失时以认证的有界 `/api/verify/runs` 发现任务；客户端不自动重试 POST，用户显式重新提交视为新任务。启动结果未知保留为 `unknown`，不能被误标为失败或清理。Runner 遇到输出文件写/flush 错误后停止记录输出但继续排空管道并等待真实退出码，终态标明 `output_unavailable`。

本轮完整聚焦选择保留前轮 429 项并新增 35 项，结果 **464 passed in 20.11s**。新增覆盖路径替换/链接/硬链接、原生 Windows 删除期间句柄保护、空中断目录容量、四种终态收据失败、弱密钥真实登录、实际 route/handler 失败 ID、受限工作线程、最终撤权及确认后超时不重放。最新 verifier、前端重连和全 PR Python 3.8 静态结果见交接 result-13.json；未部署或合并，机器人当前 head 的真实代码评审仍由协调器维护 gate。

## 72a632 后续复审：未知提交和持久产物

VerifyPage 不再以前后两次列表差集猜测丢失 POST 响应对应的 run。每次开始先清空旧 ID，POST 不依赖前置列表成功；失败结果保持 unknown，授权列表仅供人工选择，不自动重发或接管并发操作者的任务。

Verify 根目录的现存祖先在 prune/capacity/create 前经 no-follow 目录校验；创建根时逐级验证，并在支持的平台同步新目录项。容量扫描错误不再被 `os.walk` 静默吞掉。权限/取消检查发生在回收前、容量扫描后及每个完成目录回收校验点；拒绝或取消不会删除已有完成证据。`run.json` 在启动前 flush/fsync，成功后同步 run/root 目录；终态临时文件 fsync 后原子替换，并在支持目录 fsync 的 Unix 平台同步其父目录。Windows 不宣称目录 fsync 耐久性。存储不支持所需启动前同步时不启动子进程。

Runner 写截断标记失败时将输出标为 unavailable，仍等待真实子进程退出并记录退出码。列表跳过畸形 `created_at`；旧的 13 位毫秒目录继续发现，优先采用可用的创建元数据，再按时间戳回退。`result.json` 遇不安全链接返回不暴露目标内容的 `uncompleted` 状态；启动元数据仍严格拒绝不安全链接。

运维敏感接口仅接受规范 URL-safe Base64 格式且可解码为至少 32 字节的签名密钥，并拒绝已知可预测样例/占位值。它不能证明任意操作者密钥的熵；部署仍须在 API 进程环境设置独立 `secrets.token_urlsafe(32)` 密钥。原生 Windows 文件夹句柄、Unix `O_NOFOLLOW`/dirfd 和目录 fsync 分别按平台能力验证；没有扩展成通用任务队列或自动重放系统。

本轮补充：新建 Verify 根目录前也验证已有祖先路径，防止链接祖先在清理或容量扫描之前被误用。运行目录和元数据写入沿用已验证的目录描述符；元数据创建失败后，仅在该新目录身份仍匹配且内容符合不完整产物规则时清理。目录 fsync 只在支持它的 Unix 平台执行，Windows 验证文件 fsync，不宣称目录项持久化保证。

本轮后续复审补充：结果收据不能覆盖 `run.json` 的 owner、run ID、创建时间或原始参数；只有含有效 `finished_at` 的完整终态收据才能证明完成。latest-report 扫描最多检查 200 个候选且累计最多读取 32 MiB，单个报告仍受 16 MiB 限制。配置文件检查要求普通文件并将读取限制为 1 MiB，拒绝 FIFO、链接/reparse 和超大文件，避免占住唯一运维工作线程。

## 83059fd 后复审：准入、回收与读取

同一进程的 VerifyService 实例共用一把准入锁，串行执行容量检查、目录创建和启动，
并与完成产物回收使用同一把锁，避免两个 Dashboard 请求按相同旧库存各启动一个
任务。已有 API 是同步路由，Agent 运维 handler 仍经原有专用 worker 执行；取消
标记与最终 launch claim 保持独立的短锁，不在事件循环等待 Popen。此锁不承诺
跨 Bot/Dashboard 进程的硬磁盘配额，也不限制既有运行中任务的后续产物增长。

完成产物回收在原有授权/取消 claim 成功后，才在已持有且核验身份的目录中原子
发布 `cleanup.json`：只保存此前验证的 owner/run ID 元数据及完成收据，最多
64 KiB，文件 fsync，Unix 另同步目录。所有 payload 先删除，原始元数据随后删除，
cleanup 收据最后删除。任一中间 unlink 失败，后续服务实例仍可凭该收据验证并
完成原目录的回收；不会把未完成/未知任务猜测为可清理。若最后空目录 rmdir
失败且已无收据，该空目录仍按既有中断目录规则保留、不占运行数量额度，仍占
总条目额度，必要时由操作者检查。没有新增任务数据库或自动重放机制。

清理的取消语义与启动一致：取消/撤权先于同步 claim 时零删除；claim 已成功的
清理可能继续完成，不宣称取消能回滚已取得执行权的文件操作，也不恢复已消费
确认。真实测试在预验证之后、删除 claim 之前取消，原证据逐字节保留。

活动输出流在整个 generator 生命周期持有经过 no-follow 校验的运行目录：Unix
持有共享 flock，回收以非阻塞独占 flock 跳过活动读者；Windows 继续使用不共享
删除的目录句柄。读取完成或连接关闭释放保护，后续回收才可执行。已完成流在
读取前捕获合法终态，保留真实退出码。测试覆盖同实例、另一服务实例和独立
Python 读取进程，均不执行真实运维 suite；流有原有 300 秒上限。

Verify 专属认证先检查签名配置再解码 token，避免 PUBLIC=true 下缺失/开发密钥
由底层认证抛出 500；这类配置返回 503，零 token 解码和服务访问。有效显式密钥
仍必须通过真实 Bearer 验证；普通本地登录不变。密钥仍须由操作者独立使用
`secrets.token_urlsafe(32)` 生成，格式、长度及拒绝已知弱值不能证明任意人选
密钥的熵。此限制不通过新增熵估计器或写入源代码的实际密钥掩盖。

共享 EnvService 恢复支持管理员配置的链接文件：先解析目标，再沿用普通文件、
打开身份和 1 MiB 有界读取检查；Connectivity、Dashboard chat/vision 均有实际
消费者回归。运维 `check_config` 显式选择 `allow_linked=False`，继续拒绝链接，
保留脱敏、FIFO/超大文件拒绝及无配置写入的边界。

latest-report 不再先截取 flat 布局的前 200 条：最多发现 10000 个报告路径，
两种布局统一按合法创建时间排序后，仅读取前 200 个候选，继续保留单报告
16 MiB、累计 32 MiB 预算和旧报告回退。发现超限时诊断并返回空，不假称旧候选
是最新。列表跳过 NaN/Infinity 等非有限时间；认证 runs 列表的预期容量错误
转换为不泄露路径的 503。Unix fsync 顺序测试预建 root，单独验证收据文件、
run 目录和 root 目录均在 Popen 前同步，Windows 仍不宣称目录 fsync 保证。

提交仍没有隐式 POST 重试：丢失响应显示 unknown，并通过已认证列表人工核对，
不猜测其他操作者的新任务；明确重新点击开始代表新工作。Agent 的消费确认不能
重放。故本轮不按机器人建议加入持久幂等键平台，也不宣称 HTTP exactly-once。
受控 Popen 仍是固定仓库入口、允许的 suite、有界字面 case 和 `shell=False`；
元字符子程序测试证明不会转成 shell 执行，不做破坏 argv 的 shlex 转义或关闭扫描。

本轮完整 task13/相邻选择 **877 passed、4 skipped，35.57s**；真实前端异步组件
**6 passed**，包括未知响应不接管无关任务、不重发 POST 与同 ID 重连。详细命令、
隔离 verifier 和完整 PR Python 3.8 静态证据写入主协调 result-13.json；未执行
真实线上运维、QQ、部署或合并。跳过项包含本机不支持的 Unix/平台路径；静态
Python 3.8 解析不等于原生 Linux/Python 3.8 执行。当前 head 的实际机器人代码
评审和中央批准仍是独立门禁。

## 472bffc 后复审：报告权限与失败分支

POSIX Verify 根目录和运行目录以 `0700` 创建，runner 将 `umask` 收紧为 `0077`，
使 verifier 派生的报告目录/文件及终态收据不向同机其他普通账户开放。报告路径继续
通过受控 runner 和继承的目录描述符访问；实际隔离子进程测试验证报告落盘及
latest-report 可读取。Windows 使用平台 ACL，不宣称 POSIX mode 等价。

事件流先取得目录共享读锁，再校验运行元数据；若回收在读锁建立前已移除目录，
映射为现有 unknown-run 结果。回收持有独占非阻塞锁，不能在活动流读取期间删除。
Verify 页面将收到的 4xx 拒绝与传输/5xx 的未知提交结果区分，前者直接展示拒绝，
不进行列表猜测或重放；后两者仍保留 unknown 与人工核对流程。

超过 1 MiB 的环境文件仍 fail-closed，不会被当作空文件写回。连通性检查返回原有
脱敏失败，Dashboard 概览保留其他状态并单独标明配置不可读取；Dashboard chat/vision
采用既有环境变量/default fallback。回归覆盖确保拒绝更新不会覆盖原文件。

日志尾读测试现在统计底层 `os.read` 字节数，验证它不超过 128 KiB 上限加边界探测；
报告候选 cap 测试强制前两个候选无效并确认只检查两个，不再被首个有效候选提前
返回的路径误满足。线程池中的 filesystem syscall 若被内核/远程挂载无限阻塞，Python
不能安全终止该线程；因此唯一运维槽会保持占用而非提前释放后并发执行。运维配置应
使用本机受控文件系统；本轮不引入可泄漏后台线程的“超时退休”机制，也未验证网络挂载。

## 当前 head 复审补充

- 模型回调若把 `tool_context` 声明为 positional-only，运行时按位置传递；关键字回调、`**kwargs` 回调及不可检查回调维持原有兼容方式。
- Verify 清理在直接子项扫描达到上限时立即 fail-closed，不先创建不受限的候选列表。新建运行目录的清理失败会记录仅含异常类型的日志，并在仍能安全访问原目录时写入 `cleanup-failure.json`，由认证运行列表显示 `cleanup_failed`，不把内部异常文本暴露给调用方。
- POSIX 根目录替换回归测试运行真正的临时 verifier 子进程；断言 `--output-dir` 指向继承的运行目录描述符，报告写入被移动的原目录而非替换后的 symlink 目标。
- VerifyPage 重连失败保留所选 run ID 和现有输出，提示可重试重连，不触发第二次 POST。

本轮聚焦验证：相关 pytest 256 passed、4 skipped；离线 verifier `agent_registry/phase5_admin_tools` passed；前端 `node --test dashboard/web/tests/verify-page.test.cjs` 8 passed；变更 Python 文件的 Python 3.8 AST 检查通过。平台跳过及最终当前 head 的 bot review 状态以主交接文件为准。

## 最新复审：Verify 路由与文件遍历

`/api/config` 路由级统一依赖真实已验证身份，避免新增或未来 handler 忘记逐个绑定依赖。Verify 运行列表把文件系统错误映射成不含路径/异常内容的 503；验证 run snapshot 在完整元数据和结果读取期间持有 artifact reader 锁，避免与已完成产物回收并发删除。容量扫描和递归清理均使用 `scandir`，限制条目数与深度并在超限/遍历错误时 fail closed；清理先做完整验证遍历，超限时不删除已发现的内容。远程/阻塞挂载仍是需运维接受的可用性边界：worker lease 不会在底层调用结束前释放，也不会用新线程掩盖卡住的 syscall。

本次复审增补验证：配置路由无认证拒绝；Verify 列表的 `OSError` 返回脱敏 503；清理超过条目预算前不删除文件；容量恰好达到上限时 fail closed。聚焦验证命令与实际结果写入主协调器 `result-13.json`，Python 3.8 静态解析针对本次变更文件复核。
# Task 13 current-head follow-up: local operational reads

`read_logs` and `check_config` now use only server settings; request `ctx.extra` cannot override their filesystem paths. Local-storage validation and the subsequent read both run inside the single operations worker, keeping potentially blocking path resolution off the event loop. Linux resolves the longest matching entry in a bounded `/proc/self/mountinfo` snapshot and rejects known remote and FUSE filesystems. Windows accepts only a fixed local drive and rejects UNC or mapped remote drives. Unknown platforms fail closed. Existing regular-file, no-link, size, and identity checks remain in force.

The mount-table check prevents configured paths on identified remote mounts from monopolizing the sole worker. It is not a guarantee against a local device/kernel stall or an administrator changing mount topology after validation; paths must remain on operator-controlled local storage. Python cannot safely terminate a thread blocked inside a filesystem syscall, so the slot remains occupied until the worker actually exits. Tests cover most-specific mount selection, escaped mount points, path-boundary matching, and rejection inside the worker without touching production paths.

## ac0bf903 review follow-up

JWT signing-key validation applies in `_secret_key`, so all Dashboard routes using
the shared JWT dependency reject weak keys when configured as public or bound to
a non-loopback host; local loopback development remains compatible. The
validation rejects short, low-diversity, repeated-run and known-default values,
but cannot prove operator-chosen secret entropy. Generate deployment secrets with
`secrets.token_urlsafe(32)` and keep the configuration restricted.

The synchronous `run_verify_suite` and `check_config` compatibility functions
now take the same nonblocking single-operation slot as the registered
worker-backed handlers. This prevents direct callers from running concurrent
verification or configuration I/O outside the worker bound. Latest-report
discovery treats a candidate removed by concurrent retention cleanup as stale
and continues to the next valid report; other storage I/O errors still surface
as unavailable. The LogsPage unavailable-state regression executes its
component with a rejected API request and asserts the rendered alert.

## 62c41d6 review follow-up

JWT signing and verification reject explicitly configured weak keys even if `DASHBOARD_HOST` is set to loopback and Uvicorn uses a different bind address. Public and configured non-loopback deployments require a persistent `DASHBOARD_SECRET_KEY` generated with `secrets.token_urlsafe(32)`. Local development without an explicit key can still use the process-local random key for ordinary Dashboard routes. `start_dashboard.ps1` supplies a random key for the session when `-SecretKey` is omitted.

The ECS installer validates a supplied Dashboard key against the same application rule before replacing Supervisor configuration. Upload the matching Dashboard source before running the installer with this key. A bot-only installation with no Dashboard key preserves any existing Dashboard Supervisor configuration.

Overview applies the existing operational redactor to each allowlisted configuration value while retaining its key name as context. Verify report discovery now requires UUID-layout run metadata to match both the service owner and directory run ID; legacy timestamp directories remain supported. Genuine discovery and report I/O failures become sanitized unavailable responses, while unsafe, malformed, or partial report candidates can still be skipped in favor of a valid older report. Log list/tail storage faults map to unavailable rather than empty/invalid-request results, and the Logs page renders an explicit unavailable alert. Mountinfo decoding includes the kernel `\\012` newline escape. Reader tests exercise FIFO and symlink rejection at `read_log_tail`, and verifier config checks assert the parsed value actually came from the configured isolated file.

The verifier subprocess source audit remains unchanged: the service constructs an argument vector from `sys.executable`, the fixed repository-owned runner and verifier paths, allowlisted suites, bounded case values and a server-selected output path; both Popen sites pass `shell=False`. Requests cannot supply an executable or arbitrary command. `shlex.escape()` is inappropriate for an argv sequence and would alter argument semantics on Windows.

This repair selection: focused Dashboard/Agent tests `450 passed, 8 skipped`; the isolated `agent_registry` plus `agent_permissions` `phase5_admin_tools` verifier cases both passed; frontend production build passed; changed Python files passed the Python 3.8 AST grammar check. A wider Dashboard+Agent selection additionally produced one failure in the untouched login/config frontend runtime harness (`test_dashboard_frontend_runtime_auth_and_config_recovery`); the focused security and Logs page selections pass. No real verification suite, QQ action or deployment was run.

## Current-head review follow-up

Dashboard log tails now use the same opened-file identity boundary as Agent log reads. The API validates a single allowlisted filename, rejects links and hard-linked files through the shared descriptor reader, and limits the byte snapshot before decoding; a missing log still returns an empty list and unsafe/unavailable reads return a sanitized client error. Historical `PROXY_AUTHORIZATION` and underscore/hyphen authorization assignment names are masked even when the secret is no longer present in the process environment.

Verify capacity traversal opens every child directory without following links and scans through the held descriptor on POSIX; Windows holds identity-checked directory handles that deny replacement while scanned. Report discovery now visits at most `MAX_ARTIFACT_ENTRIES` actual directory entries, including non-report directories, and fails closed with a sanitized unavailable result when that budget or traversal safety is exceeded. Completed-run artifact readers and pruning coordinate through a per-run Windows mutex held for the complete reader lifetime; a process crash releases ownership as an abandoned mutex, allowing the next reader or pruner to recover. POSIX continues to use descriptor-backed `flock` coordination.

The repeated static `Popen` warning was audited rather than mechanically escaped: the service constructs argv from `sys.executable`, the fixed repository `tools/verify_features.py`, allowlisted suite names, bounded case values, and a server-selected output path; the internal runner passes that argument vector directly with `shell=False`. Sequence arguments are not shell syntax, and applying `shlex` escaping to them would change Python/Windows argument semantics. No arbitrary command or executable is supplied by a request, and the existing metacharacter/no-shell and exact argv tests remain the evidence boundary.

## 627537ce 后复审：根目录、日志与清理快照

Agent 验证服务固定使用服务端 `REPO_ROOT`，不再接受 `ctx.extra.repo_root` 选择被执行的验证脚本。Dashboard `EnvService(allow_linked=False)` 沿每级父目录以 no-follow 目录句柄打开配置文件，并继续验证普通单链接文件、文件身份及 1 MiB 上限。运维路径的本地盘检查先解析父级链接别名，再依据实际目标所在卷/挂载检查；链接目录本身仍由 no-follow reader 拒绝。

Dashboard 日志列表与尾读使用同一普通单链接文件边界；列表跳过尾读会拒绝的链接，尾读返回前逐行应用现有 operational redactor。完成产物清理先构建有界验证快照，删除只遍历已验证名称和身份；授权后的 `cleanup.json` 由回收代码显式加入快照。验证之后出现的新条目不会进入删除集，并会阻止最终空目录移除，留待人工检查。

复审测试现在确认元数据 fsync 注入发生于运行目录和 `run.json` 已创建之后，再证明 Popen 未调用；报告扫描测试通过目录计数证明触及配置条目上限后停止。`verify_runner` 的 subprocess 告警经源路径审计：上游使用固定 Python 可执行文件、固定仓库脚本、allowlist suite、有界 case 和服务端输出路径组成参数列表，`shell=False`；runner 按参数列表启动 verifier，不接收请求提供的可执行路径或任意 shell 命令。保留元字符字面参数回归，不使用会改变参数语义的 `shlex`，也不抑制扫描器。

本轮新增 EnvService 父级链接/真实挂载目标、Dashboard 日志凭据脱敏与链接一致性、回收快照竞态、耐久性失败注入及遍历计数测试。最终测试命令与结果记录在主协调器 `result-13.json`；本机 Windows 不执行 POSIX-only witness，未执行真实运维 suite、QQ 动作或部署。

## Current-head review fixes

Operational log/config mount checks execute only in the bounded worker, not on the async caller before submission. On Windows, cross-process artifact coordination uses a named mutex instead of a semaphore so owner-process exit produces `WAIT_ABANDONED` and the next reader/pruner can safely take over. Regression tests assert remote-path checks run off the event-loop thread, Windows crash recovery (native-only), explicit metadata-size rejection using valid oversized JSON, and a fabricated disabled tool call's executor denial without pending-action creation.

Dashboard log and Verify artifact access use the same local-controlled-storage check and report storage failures as unavailable rather than successful empty results. Verification admission uses a cross-process lock (POSIX file lock or Windows named mutex), while run-list and stream APIs expose bounded, sanitized diagnostics for unreadable or unavailable artifacts. Connectivity checks convert configuration-file I/O failures into the existing sanitized failure result. Recognized FUSE mount types, including `fuseblk`, are rejected. New tests instrument actual tail/report read budgets and verify executor denial paths; they do not run operational suites or contact QQ.

## ac26a6f review repair

Connectivity provider tests load the environment file in a two-worker bounded executor, keeping synchronous configuration I/O off the Dashboard event loop. Log listing scans at most 1,000 directory entries and returns/stats at most 200 allowlisted files; a missing log directory is reported as unavailable, while a missing individual file remains an empty tail. Tail reads seek back to the observed offset after the line-boundary probe, so the final byte is retained within the 128 KiB snapshot.

`run_verify_suite` rejects case strings over 256 characters and more than 100 cases in the registered schema, before an oversized request can create a PendingAction. POSIX admission coordination locks a validated stable parent-directory lock file instead of creating `artifacts/verify` merely to acquire a lock; cancellation or authorization denial before launch therefore leaves no runs root. The fixed `verify_runner.py` argv and `shell=False` subprocess boundary remain unchanged; the static scanner warning is audited with the existing fixed-path, allowlist, bounded-argument and metacharacter tests.

Verify starts through the Dashboard limit the raw request body before JSON parsing, including chunked requests, and validate suite and case limits before calling the service. On Windows, the stream retains a directory handle that blocks pruning. The named mutex covers opening the reader or pruning the run and is released on its acquiring thread. Reconnect restores the displayed output if the request fails. Agent log reads report a disappearing storage directory as unavailable and record an error audit.

Operational tails repeat short reads within the captured file length. Redaction masks the remainder of an unquoted credential assignment line, including whitespace in old values. The ECS signing-key preflight passes the key to the unprivileged validator over standard input so validation does not depend on `runuser` retaining its environment.

## 5b9caa8 follow-up review

Verify root validation opens an existing artifacts root through the shared no-follow directory reader before listing or report traversal, so a symlinked root reports unavailable rather than appearing empty. Malformed creation timestamps, including JSON booleans, are excluded from run/report ordering. Latest-report discovery skips candidates that exceed the remaining aggregate read budget and continues to smaller older reports while retaining per-report and total byte caps.

The final live actor/group/admin/developer-mode launch claim now occurs immediately before creating the per-run directory. A denied claim leaves no run directory or files and does not restore the consumed confirmation. If a claim wins, it remains an in-flight one-shot operation and is not replayed or rolled back.

Connectivity configuration parsing has a nonblocking two-slot reservation paired with its two-worker executor. Reservations remain occupied until the actual blocking read returns, even if the awaiting request is cancelled; saturation rejects new probes instead of queueing an unbounded backlog. Dashboard log listing selects the newest 200 files from its bounded scan window, indicates truncation in `/api/logs` and overview, and displays a LogsPage notice. Agent reads return the existing missing/empty response if an allowlisted log disappears, without converting other path/storage failures to success.
## Current review repair: bounded reads and launch boundary

The Dashboard `/api/logs` response remains the historical array; `X-Logs-Truncated` reports whether the bounded scan or result cap omitted entries. The service examines at most 1,000 directory entries and retains the newest 200 eligible files found in that scan. If the scan itself is truncated, entries outside the inspected window may include newer files, so the UI calls the listing incomplete rather than claiming the omitted files are older. Unsupported safe-read primitives and unavailable log storage are storage errors, not invalid filenames or successful empty results.

Latest-report discovery validates and caches each run's metadata once and caps aggregate metadata reads separately from report-body reads. It skips candidates that do not fit the remaining report-byte budget so a smaller valid older report can still be returned. The Verify page reports report-fetch failure separately from stream interruption and retains the accepted run ID for reconnect without another POST.

The final launch authorization/cancellation check runs immediately before the fixed `Popen` call. That synchronized check is the launch claim: if cancellation or authorization revocation wins before it, no child starts; this call's incomplete metadata/output files are removed through the held, identity-checked run directory, and the Dashboard returns a sanitized 403/409 rather than a storage error. It does not restore the consumed confirmation. After the claim, the spawn may proceed and a later cancellation cannot safely undo it. The operation is one-shot; a caller must inspect the run list if the response is lost and must not retry automatically. Cancellation after the claim but before OS process creation remains an unavoidable narrow in-flight boundary, not a guarantee that a thread or process launch can be rolled back.

The offline `phase5_admin_tools` verifier checks default-off schema, executor and direct-handler denial, then checks enabled administrator reads and the direct verification handler. For the enabled handler, it injects a stub service factory that records the admission call and reports an uncompleted synthetic run; it never launches a real verification process or performs QQ effects. Focused service tests separately exercise cancellation/revocation ordering and assert that denied pre-spawn requests do not call `Popen`.

## Main integration: 466240b

Integrated `origin/main` at `466240bc29b535581aca5f288ca9281401c8ae9d` into the existing PR13 branch. Conflict resolution retains the main policy snapshot, fail-closed policy-store reads and update timeout warning alongside PR13's developer-tool schema/executor gates and verification run-ID timeout diagnostics. Both Dashboard chat regressions and both command-documentation sections remain. The policy regression now expects both `developer.enabled` and `reply.developer_mode` writes to be rejected by the stricter main validator; a permitted tool preference and forged context flag still cannot enable operational tools.

Post-integration verification on Windows:

- Focused Dashboard/security/Verify/Agent/policy selection: **489 passed, 7 skipped**.
- Expanded Dashboard, Agent and policy selection: **1573 passed, 14 skipped, 2 failed**. The unchanged frontend runtime harness still fails because its successful-login fetch stub omits `response.ok`. The unchanged science cancellation witness has a 10 ms budget covering asynchronous policy revalidation and can time out before entering the solver. It also fails in isolation when the exact `origin/main` executor source is loaded in memory; no other worktree or branch was modified for that comparison. Neither failure is reported as a pass.
- VerifyPage and LogsPage Node regressions: **12 passed**; Vite production build passed.
- Isolated `agent_registry` and `agent_permissions` `phase5_admin_tools`: **2 passed**, using the synthetic verification service rather than launching operational suites.
- Python 3.8 AST grammar validation: **46 Python files** changed relative to main passed; Git whitespace/conflict checks passed.

The prior exact-head Sourcery check was `COMPLETED/SKIPPED`; the account exhausted its trial review allowance. A skipped or older-head check is not current review approval. No GitHub PR merge, production Bot startup, QQ action or deployment is part of this integration.
