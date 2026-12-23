# Magpie 模型路由与 Dashboard 连通性

所有非生图模型调用使用共享模块 `plugins/arteta_model_gateway.py`，
OpenAI 兼容模型名固定为 `group/artetabot`。供应商 API key、模型优先级、
失败回退与图片能力选择由已有 Magpie 路由组管理，应用不复制这些规则。

## 覆盖范围

| 调用链路 | 接入 |
| --- | --- |
| QQ 对话、Agent 激活、Agent 工具循环、旧 Function Calling | 共享网关 |
| QQ 和 Dashboard 算法解题 | 共享网关 |
| QQ 和 Dashboard 图片识别 | 共享网关；不再直连 SiliconFlow 备用服务 |
| 日报、周报 | 共享网关 |
| 搜索 bridge 的模型摘要 | 共享网关；搜索请求走项目公开检索后端，不调用包内独立 Grok 模型 |
| 图片生成 | 保持独立 `IMAGE_API_URL`、`IMAGE_API_KEY`、`IMAGE_MODEL` |
| football-data、搜索 bridge、X bridge 认证 | 保留各服务认证，不属于模型供应商密钥 |

`DEEPSEEK_API_KEY/URL/MODEL`、`ALGO_API_KEY/URL/MODEL`、
`VISION_API_KEY/URL/MODEL`、`SILICONFLOW_API_KEY`、`GROK_API_KEY/URL/MODEL`
不再用于上述生产模型入口。旧字段可以保留在原环境文件中作为回滚资料，
本次不自动删除生产密钥。部分兼容变量和函数仍保留旧名称，但其值来自共享网关。

## 网关连接配置

这些字段只从运行环境读取，不通过 Dashboard 编辑：

```dotenv
ARTETA_MAGPIE_URL=http://127.0.0.1:3425/v1
ARTETA_MAGPIE_API_KEY=
VISION_TIMEOUT=60
DEEPSEEK_TEMPERATURE=1.15
```

URL 可以是网关根地址、`/v1` 地址或完整 `/v1/chat/completions` 地址，
共享模块统一规范化。未提供密钥时，本机 loopback 使用占位 bearer；
如果 Magpie 本机也启用了认证，应提供对应网关凭据。非 loopback 地址必须
提供 `ARTETA_MAGPIE_API_KEY`。它是网关凭据，不是任何上游供应商 API key。
禁止在 URL 中夹带账号密码。新文件部署时必须包括共享模块。

2026-12-16 ECS 已启用本机 Magpie 优先，生产 `ARTETA_MAGPIE_URL` 为
`http://127.0.0.1:13426/v1`。这是 Nginx 传输层入口，模型名和凭据规则不变；
隧道不可用时自动转 ECS Magpie。见 [本机优先设计](magpie-local-preference.md)。

Bot 通过 NoneBot 配置读取，Dashboard 通过 `DASHBOARD_ENV_FILE` 指定的文件读取，
缺项再读进程环境。单独运行的搜索 bridge 使用 `ARTETA_ENV_FILE`（默认 `.env.prod`）。
确保这些进程指向同一网关。更换网关地址/凭据需要重启对应进程；
只调整 Magpie 路由组的供应商或模型时不必修改应用配置。

## Dashboard API

页面导航从“配置密钥”改为“服务连通性”，提供六项只读测试：
Magpie 文本、Vision、生图、足球数据、搜索桥接、X 抓取。

```text
GET  /api/config/providers
POST /api/config/providers/{provider}/test
```

测试请求体为 `{}`，额外字段返回 422。列表只返回
`id/label/description/model`，不返回已保存凭据、字段表单或候选值。
两类 API 都要求有效的 Dashboard 管理员 bearer 登录；只读模式也可以测试。

`magpie` 与 `vision` 先确认 `/v1/models` 提供 `group/artetabot`，
再实际调用文本/1x1 PNG 请求。成功返回 `ok`、`provider`、`duration_ms`；
失败只返回脱敏诊断，不把供应商响应体或密钥传给页面。文本通过不代表图片能力通过。
模型测试会消耗少量上游额度；生图仅查询当前模型目录，不实际生成图片。
搜索桥接使用固定小查询；X bridge 使用带认证的 `/probe`（需同步部署新版 bridge），
不依赖可能删除或不可达的固定推文。桥接测试验证服务认证及响应，
不能替代 QQ 实机、浏览器登录态或完整外部业务验收。

以下写入入口已移除：

```text
POST /api/config/providers/{provider}/validate
POST /api/config/providers/{provider}/apply
GET/POST /api/config/keys*
POST /api/config/restart-bot
```

不存在验证 receipt、配置落盘或自动重启流程。Agent 的配置工具也不开放网关凭据。
原 Agent `update_config` 工具已移除。`check_config` 默认隐藏且禁止执行；仅服务端显式开发模式下，实时 Bot 上下文中的管理员经二次确认可以脱敏只读检查，不能写配置。详见 [开发运维工具边界](simplification-13-developer-tools.md)。

## 本地验证

```powershell
python -m pytest tests/test_model_gateway.py tests/dashboard/test_connectivity_service.py tests/dashboard/test_config_api.py tests/dashboard/test_config_page_frontend.py -q
python -m pytest tests/test_arteta_vision_config.py tests/test_arteta_chat_vision.py tests/dashboard/test_bot_chat.py tests/test_groksearch_http_bridge.py -q
npm --prefix dashboard/web run build
```

2026-12-12 本机 Magpie 0.1.6174 实测：模型目录存在 `group/artetabot`；
文本测试约 2.8 秒、图片测试约 12.8 秒，均成功。
记录在本地 `artifacts/magpie/live-connectivity.json`，未部署 ECS。

本轮验证：全量 pytest 876 passed；Python 3.8 网关与语法检查 10 passed；
全量回归后统一激活判定的默认地址，相关 Provider、Registry、默认配置、
语法及历史台账复测 224 passed（`artifacts/magpie/final-defaults-tests.xml`）。
Dashboard 构建通过；Bot 实际入口初始化及所需插件加载通过，未连接 QQ。
离线 verifier 为 53 passed、1 skipped（未安装 Playwright 自带 Chromium），
报告为 `artifacts/verify/20261212-184052/report.json`。
补充使用本机 Chrome 完成页面浏览器验证：六张卡片、零个密钥输入框、
成功/失败切换和移动端无横向溢出通过，API 使用隔离 mock，
见 `artifacts/magpie/ui/report.json` 和截图。真实模型连通性另由上面的实测证明。
全量结果见 `artifacts/magpie/final-tests.xml`；
真实入口记录见 `artifacts/magpie/startup/report.json`。
