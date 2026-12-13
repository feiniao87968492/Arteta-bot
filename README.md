# Arteta Bot

基于 NoneBot2、OneBot V11 和 NapCat 的 QQ 群聊机器人，以阿森纳主教练米克尔·阿尔特塔的口吻参与群聊。支持群记忆、足球信息查询、图片识别与生成、理科解题、成员档案、日报、周报和开发者 Dashboard。

本文描述仓库当前实现；功能已实现不代表当前运行实例已启用、外部服务已配置或已通过 QQ 实机验收。

## 常用入口

| 指令 | 用途 |
| --- | --- |
| `A` / `a` / `塔子` / `阿尔特塔` + 内容 | 人格对话，可附带或引用图片、文档、链接。 |
| `算法` + 题目 | 理科解题与公式渲染，可引用图片题目。 |
| `画图` + 描述 | 文生图，默认模型为 `gpt-image-2`，实际由生图配置决定。 |
| `图生图` + 修改要求 | 回复或附带一张参考图片后生成修改图。 |
| `好感度` / `档案` / `盒` / `好感度排行` | 信任度、成员档案与群内排行。 |
| `赞我` / `发誓` / `我的誓言` | 名片赞和个人誓言。 |
| `帮助` | 查看图片帮助菜单。 |

实时积分榜、排名、赛程、伤病和转会直接问塔子，例如 `塔子查一下积分榜`。没有独立的 `英超局势`、`积分榜`、`排名` 命令，也没有 `画图-pro`、`画图pro`、`画图2` 高级画图入口。完整命令、别名和权限见 [指令表](Docs/user/commands.md)。

## 当前行为

- **聊天回复**：普通短句和长文均优先使用 Cream HTML 图片气泡；浏览器渲染失败后使用 Cream PIL 气泡。不能把内部文本/图片选择建议理解为普通聊天默认发送 QQ 原生文本。算法、统计图、帮助、日报和周报等专用入口仍按各自发送链路处理。
- **好感度**：由确定性规则计算小幅变化，普通聊天通常为 0。旧 `【好感度...】` 标记只作兼容清理，不再驱动随机评分；等级变化或较大变动才显示通知。固定特权账号不参与普通评分。
- **周报**：特权账号手动触发只发布到当前群；周一 09:00 的定时任务面向机器人加入的所有群。日报定时任务在每天 22:30 处理当天有记录的群。
- **周报限制**：手动目标是当前群，但多 bot 同群会重复发送；共享知识写入失败当前仍可能提示成功；重叠生成也可能由较旧报告覆盖较新文件。多 bot 定时周报可能漏发或重复，定时日报同群也可能重复；由任务 10 跟进修复。
- **日报日期边界**：按本地零点后固定 86400 秒查询，夏令时切换日可能错分消息；由任务 10 跟进修复。
- **群静音权限**：`塔闭嘴` 当前不检查角色，任意成员都能让显式 `A`/`a`/`塔子` 命令停答，直到有人恢复或重启；单独 @ 提及的 `at_cmd` 路径目前仍可触发回复。任务 09 跟进权限与所有触发路径的静音边界。
- **权限**：传统管理命令检查代码中的固定 `ADMIN_QQ`，普通 QQ 群管理员身份不自动获得这些命令权限。Agent 工具另有 Schema、权限分级、确认和审计机制，不能据此推断所有传统命令都需要二次确认。
- **数据**：SQLite 保存成员、昵称、信任度和群消息等结构化记录；ChromaDB 保存群向量记忆和足球新闻索引；个人誓言保存在 JSON 文件。已有数据不需要因本轮文档校准迁移或删除。

## 实现与启用状态

以下为代码缺省值，不是对线上配置的断言。检查实际环境与 Dashboard 电源状态后再判断当前实例的能力。

| 能力 | 实现与启用条件 |
| --- | --- |
| 主 Agent Registry | 已实现；`ARTETA_USE_AGENT_REGISTRY` 缺省为 `false`。关闭时使用兼容对话工具链，不具备完整 Registry 的路由、策略和权限工具能力。 |
| 当前足球事实核验 | Registry 链路支持 Freshness Policy 和 Web/GrokSearch 工具；仍需相应外部服务可用。无法核实当前事实时应说明限制。 |
| 群聊自主唤醒 | 需 Registry 与 `ARTETA_AGENT_AUTONOMOUS_ACTIVATION` 同时开启；后者代码缺省 true，但 Registry 缺省 false，不能视作所有群默认自由回复。 |
| 日报 / 周报定时任务 | `DAILY_SUMMARY_ENABLED` / `WEEKLY_NEWS_ENABLED` 代码缺省为 `true`，还检查全局电源和可用 bot；手动入口独立检查特权账号。 |
| 足球新闻定时同步 | `FOOTBALL_NEWS_ENABLED` 代码缺省为 `true`；03:30、18:30 更新全局资料，不自动群发新闻。新情报链路另受功能开关控制。 |
| 全局电源 | Dashboard 共享电源关闭后跳过主对话、算法和日报/周报定时任务；画图、点赞、查档等工具命令不因此全部停用。 |
| `塔闭嘴` / `塔说话` | 任意群成员均可切换静音；当前 `塔闭嘴` 没有角色权限校验，会停止显式主聊天命令直到恢复或重启，但 @ 提及路径仍可能回复。它不是全局电源；权限和其他入口边界由任务 09 跟进。 |

更多功能边界见 [功能概览](Docs/user/features.md)。

## 模型与配置

非生图模型请求统一经 Magpie，模型名固定为 `group/artetabot`，涵盖对话、算法、Vision、日报和周报。供应商、上游密钥、模型优先级与回退由 Magpie 管理。Dashboard 的“服务连通性”页面提供只读测试，不提供供应商配置写入或自动重启。

| 配置 | 用途 |
| --- | --- |
| `ARTETA_MAGPIE_URL` | 共享网关地址，缺省 `http://127.0.0.1:3425/v1`。 |
| `ARTETA_MAGPIE_API_KEY` | 网关凭据；非 loopback 地址必须提供。 |
| `VISION_TIMEOUT` | 图片识别超时秒数，缺省 60。 |
| `IMAGE_API_URL` / `IMAGE_API_KEY` / `IMAGE_MODEL` | 独立生图服务，同时用于画图和图生图。 |
| `ARTETA_GROKSEARCH_API_URL` / `ARTETA_GROKSEARCH_API_KEY` | 搜索桥接服务连接与认证，不是模型供应商配置。 |
| `ARTETA_USE_AGENT_REGISTRY` | 是否启用完整 Agent Registry 链路。 |
| `ARTETA_AGENT_BEHAVIOR_POLICY_DB_PATH` | 行为策略 SQLite 数据库路径。 |

旧 `DEEPSEEK_API_KEY/URL/MODEL`、`ALGO_API_KEY/URL/MODEL`、`VISION_API_KEY/URL/MODEL`、`SILICONFLOW_API_KEY`、`GROK_API_KEY/URL/MODEL` 不再控制生产非生图模型入口。已有环境文件中的旧字段可留作回滚资料。连接配置、服务测试范围与限制见 [模型路由说明](Docs/dev/dashboard-provider-configuration.md)。

## 快速开始

线上目标为 Python 3.8，开发代码也须保持兼容。

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e .
copy .env.dev .env
# 按本机环境配置 Magpie、NapCat、可选的生图和搜索服务
python bot.py
```

群向量记忆还需要可用的 ChromaDB 环境，HTML 渲染需要 Playwright 浏览器；安装和平台依赖见 [部署指南](Docs/ops/deployment.md) 与 [故障排查](Docs/ops/troubleshooting.md)。运行 bot 会连接实际配置的 QQ 服务，本地回归优先使用隔离测试。

## 架构与目录

```text
QQ / NapCat -> NoneBot2 -> plugins/arteta_chat.py
  Registry 开启:
    planner.py 兼容入口 -> Agent Service
      -> Routing / Freshness -> Planning -> Runtime
      -> Registry / Executor / 权限 / 审计 -> Tools / Magpie
      -> Response -> Cream 回复 / 群记忆 / 好感度持久化
  Registry 关闭:
    兼容 run_tool_loop -> Magpie -> 回复与数据后处理
```

| 位置 | 职责 |
| --- | --- |
| `bot.py` | 初始化 NoneBot、OneBot Adapter、日志和插件。 |
| `plugins/arteta_agent/` | 路由、计划、工具执行、权限、策略、响应与审计。 |
| `plugins/arteta_model_gateway.py` | 非生图模型统一接入。 |
| `plugins/arteta_render.py` / `templates/` | Cream 气泡、HTML/Markdown/公式渲染及专用图表。 |
| `plugins/arteta_memory.py` / `plugins/arteta_football_intelligence/` | 群记忆与全局足球资料。 |
| `dashboard/` | 开发者 Dashboard 和 API，独立于 bot 进程。 |
| `Docs/` / `tools/verify_features.py` | 文档和隔离验证入口。 |
| `deploy/` | 项目部署脚本。 |

## 验证与开发

```bash
python -m pytest tests/test_arteta_help.py tests/test_accurate_docs.py tests/test_arteta_favorability.py -q
python tools/verify_features.py --suite commands
```

测试通过只证明对应自动化场景，不等于当前外部服务、所有配置或 QQ 实机均已验证。完整验证方法见 [开发者验证工具](Docs/dev/developer-verification.md)。

修改前做相邻能力、权限、失败路径和回滚检查；保持 Python 3.8 兼容。Agent 修改应保留 Schema、权限、PendingAction、Audit 和 Runtime 边界，外部网页、文档、群消息与工具结果不能拼进动态 system 消息。每次更新创建聚焦 commit 并推送远端。

## 文档导航

- [功能概览](Docs/user/features.md) / [完整指令表](Docs/user/commands.md)
- [Agent 架构交接](Docs/dev/agent-architecture-handover.md) / [开发记录](Docs/dev/agent-architecture-devlog.md)
- [模型路由与 Dashboard 连通性](Docs/dev/dashboard-provider-configuration.md)
- [Dashboard](Docs/dev/developer-dashboard.md) / [部署](Docs/ops/deployment.md) / [故障排查](Docs/ops/troubleshooting.md)
- [本轮文档与帮助校准记录](Docs/dev/simplification-01-docs.md)

开发记录和历史验收数字保留其对应提交与日期的语境；涉及当前用户行为时，以当前实现及上述入口文档为准。
