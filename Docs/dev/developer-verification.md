# 开发者功能验证

`tools/verify_features.py` 是本地开发验收脚本，用来快速检查当前实现的关键链路是否还能工作。它偏向安全、离线、可复现的开发者验证，不替代完整的 NoneBot + NapCat 实机联调。

## 2026-12-12 回复链路回归

### 普通文本使用旧战术板修复

- 群 `491603775` 的线上发送记录为 `reason=default_ui_image`；原代码只把传输类型改成图片，
  但短普通文本仍跳过 HTML，落入旧 `text_to_tactical_board`。现在普通回复不再按内容决定模板，
  短文本、长文本、Markdown、公式与图片附件说明统一先调用 Cream HTML 气泡。
- 浏览器失败时改用 `text_to_reply_bubble`：640px 奶油底、透明圆角、随机 WebP 配图，
  CPU 绘制放在线程池，不回退旧战术板。公式/代码降级时保留可读文本，不保证复杂排版。
- 本轮仅统一 `send_agent_answer_message` 的聊天主回复链路；专用统计图、旧指令和管理通知不改。
- 回归测试覆盖普通短文本必须调用 HTML，以及随机文本长度、浏览器成功/失败都只发送一次新气泡；
  PIL 验证中文、长文、代码、缺失配图和透明四角。

- 已复现图片只显示绿色 `get_group_members`：模型实际返回
  `<tool_call>get_group_members</tool_call>`，旧运行时将伪工具调用误当最终正文，渲染器仅显示标签内文本。
- 运行时对完整文本工具调用块最多纠正一次：要求使用标准 `tool_calls` 或直接自然语言回答；
  不从文本猜测参数、不直接执行工具，标准调用仍经过原权限层。再次返回伪调用时给出明确失败提示。
- QQ 聊天链路已移除进度播报器、心跳与自动撤回接线；旧环境变量和 `progress.*` 策略不能重新开启
  `[Plan]` / `[Action]` / `[Agent]` 等预回复消息。内部事件与用户主动查询 trace 的能力保留。
- 回归验证：`python -m pytest tests/test_arteta_agent_runtime_progress.py tests/test_arteta_agent_runtime.py tests/test_arteta_chat_commands.py tests/test_chat_historical_properties.py -q`。
  属性测试覆盖工具名、空白、重复错误、结构化恢复分支，以及仅最终回复发送和等级变更不丢失。
- 验证结果：相关运行时、Provider、工具注册、聊天、Dashboard 与渲染共 `305 passed`；
  属性测试清理后单独复跑 `5 passed`，业务文件通过 Python 3.8.20 编译。
- 已部署提交 `6ac33fe`（分支 `feat/chromadb-memory`），线上备份为
  `/opt/arteta_bot/backups/reply_fix_20261212_202749`。仅覆盖三个 Python 业务文件并重启 Bot，
  未覆盖配置、数据库或提示词运行时数据。Bot/Dashboard 均 RUNNING，QQ WebSocket 已重连。
- ECS 经 `group/artetabot` 实际验证普通问候和注入伪调用后的恢复，两者均生成正常中文；
  恢复结果气泡为 `640×178 / 8901 bytes`，四角透明。验证不向真实 QQ 群发消息。
  本地证据位于 `artifacts/reply_fix_20261212/`。

## 验证范围

- 验证渲染链路：PIL 战术板、HTML/Markdown 图片渲染、引用图预处理。
- 验证数据链路：SQLite、ChromaDB 向量记忆、本地知识库查询。
- 验证对话与命令基础健康状态：关键词判断、好感度标记、插件导入、帮助文本和点赞额度 helper。
- 验证 Agent 工具注册、权限门禁和工具路由：包括 trace、行为策略、科学工具强制调用与普通比分文本不暴露数学工具。
- 可选验证在线依赖配置与连通性，同时默认阻止真实 QQ 副作用。

## 模式

- 默认模式：运行 `core` suite，离线、无真实 QQ 副作用。
- `--suite <name>`：选择 suite，可重复传入；支持 `core`、`render`、`memory`、`chat`、`commands`、`football_news`、`agent_registry`、`agent_permissions`、`agent_loop`、`online`、`all`。
- `--case <name>`：只运行已选 suite 中的指定 case，可重复传入。
- `--online`：在所选 suite 后追加 `online` suite，用于外部依赖检查。
- `--allow-side-effects`：仅解除在线 suite 的副作用门禁提示；当前脚本没有自动执行真实 QQ 操作。
- `--list-suites`：列出可用 suite 和 case。
- `--json-only`：只输出 JSON 摘要，适合脚本调用。

## 常用命令

```bash
python tools/verify_features.py
python tools/verify_features.py --suite all
python tools/verify_features.py --suite core --online
python tools/verify_features.py --suite render --case html_to_image
python tools/verify_features.py --suite agent_loop --case does_not_expose_math_tool_for_scoreline_chat
python tools/verify_features.py --suite agent_loop --case lets_llm_choose_memory_for_yesterday_prediction_score
python tools/verify_features.py --list-suites
```

## 输出

每次运行会创建 `artifacts/verify/<timestamp>/`，包含：

- `report.json`：机器可读报告，包含 suite、case、状态、耗时、产物路径和详情。
- `summary.txt`：人工可读摘要。
- `artifacts/`：图片、文本、SQLite/Chroma 临时数据、错误 traceback 等 case 产物。

状态含义：

- `passed`：case 验证通过。
- `failed`：case 执行失败或结果不符合预期，命令退出码为 1。
- `skipped`：缺少可选配置或当前环境无法安全执行。
- `manual_required`：需要人工明确允许或实机验证；不会自动执行真实 QQ 副作用。

## 隔离与环境前提

- 验证脚本会在每次运行前自动设置隔离路径，避免默认写入正式开发数据：
  - `ARTETA_DB_PATH`
  - `ARTETA_CHROMA_DIR`
  - `ARTETA_SWEARS_FILE`
- `render/html_to_image` 依赖 Playwright Chromium；未安装时该 case 会标记为 `skipped`。
- 如需实际验证 HTML/Markdown 图片渲染，先执行：

```bash
python -m playwright install chromium
```

## 建议使用方式

### 属性测试与重构证据

历史修复对应关系、性能统计口径、形式化模型及其未覆盖边界见
[性能与正确性重构记录](refactor-evidence.md)。
`python -m pytest tests -q` 自动隔离数据库与每个测试的行为策略文件。
默认属性检查最多生成 200 个样例；`HYPOTHESIS_PROFILE=deep` 提升到 2,000。
Z3 证明入口为 `python tools/prove_agent_invariants.py`，不会连接 QQ 或生产数据库。

- 日常修改后先跑：`python tools/verify_features.py`。
- 修改渲染、记忆、命令等局部功能时，优先跑对应 suite 或 case。
- 发版前跑：`python tools/verify_features.py --suite all`，并按需追加 `--online` 检查外部依赖。
- 遇到失败时先查看终端输出，再打开本次 `report.json`、`summary.txt` 和相关 artifact。常见环境阻塞包括缺少 `chromadb`、Playwright Chromium 未安装、在线 API Key 未配置。
