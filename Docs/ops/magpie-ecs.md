# ECS 常驻 Magpie

## 目标与边界

- 使用官方 Linux CLI 运行 `magpie serve`，不自建替代网关。
- 运行用户 `arteta`，二进制 `/home/arteta/.local/bin/magpie`，配置由 Magpie CLI 管理。
- 只监听 `127.0.0.1:3425`，不开放公网模型网关或管理端口。
- systemd 系统服务 `magpie` 随服务器启动，进程退出自动重启，不依赖 Windows 登录、休眠或 SSH 隧道。
- API 密钥通过官方加密备份/恢复迁移；不迁移订阅登录，不修改本机其他 Agent 的账号或路由。
- 常驻只保证网关运行方式；上游额度、供应商故障和服务器网络仍会影响模型调用。

## 安装与配置

1. 从 `https://usemagpie.ai/install.sh` 获取官方安装器，使用 `--tui` 安装到 `arteta` 用户。
   下载受阻时可用官方 `https://usemagpie.ai/api/latest` 的 Linux CLI 文件源；安装前核对其中 SHA-256。
   首次启动需要 Bun；若自动下载受阻，从 npm 官方 `@oven/bun-linux-x64` 对应版本获取，
   校验 registry 的 SHA-512 integrity 后放到 `/home/arteta/.local/bin/bun`。
2. 本机用 `magpie backup <临时备份文件>` 创建口令加密备份，经 SSH 上传。
3. 以 `arteta` 用户执行 `magpie restore --no-agents --no-library --no-sign-ins --no-usage <备份>`。
   备份和口令不得写入仓库；恢复后删除服务器上的传输副本。
4. 上传仓库 `deploy/magpie.service` 到 `/etc/systemd/system/magpie.service`，然后：

```bash
systemctl daemon-reload
systemctl enable --now magpie
systemctl status magpie --no-pager
```

5. 验证 `group/artetabot` 的真实模型请求后，备份 `.env.prod`，只将
   `ARTETA_MAGPIE_URL` 改为 `http://127.0.0.1:3425/v1`，重启 Bot 与 Dashboard。
6. 验证自动恢复、QQ WebSocket、服务健康和不依赖原隧道的模型调用后，停用 Windows
   `ArtetaBot-Magpie-Tunnel` 计划任务。Windows Magpie 本体继续保留。

## 运维

```bash
ssh arteta "systemctl is-enabled magpie; systemctl is-active magpie"
ssh arteta "systemctl restart magpie"
ssh arteta "journalctl -u magpie --since '10 minutes ago' --no-pager"
ssh arteta "runuser -u arteta -- env HOME=/home/arteta /home/arteta/.local/bin/magpie group artetabot"
```

只用 Magpie CLI 修改 ECS 路由/提供商，不手改其 JSON 配置。ECS 与 Windows 之后是独立配置，
本机调整路由不会自动同步到 ECS。更新前备份，更新后进行真实模型健康检查。

## 2026-12-12 上线记录

- Magpie `0.1.6343`（官方 Linux CLI SHA-256
  `3ce66179c3df746ed21a83ec3541ac4977151b987256fea85293081be083be0d`），Bun `1.4.2`。
- `artetabot` 保持 `order` 与既有四个模型的顺序，不改变路由组配置。
- 网关已设为开机启动，监听 `127.0.0.1:3425`。通过真实文本、结构化工具调用与工具结果综合测试。
- 主进程被 SIGKILL 后约 5 秒自动恢复，`NRestarts=1`，恢复后再次通过上述模型测试。
- Bot/Dashboard 均 RUNNING，QQ WebSocket 正常；Windows `ArtetaBot-Magpie-Tunnel` 任务已停用，
  本机 Magpie 和其他 Agent 保持不变。传输用加密备份已从两端删除。
- 环境切换备份：`/opt/arteta_bot/backups/magpie_ecs_native_20261212_225241/.env.prod`，
  验证摘要在同目录 `result.json`。该目录包含生产密钥，只限管理员读取，不进入 Git。
- 可回滚到上述 `.env.prod` 备份，再重启 Bot/Dashboard；回滚到旧地址还需重新启用本机隧道任务。
- 迁移的备份包含其他提供商设置，但未迁移订阅登录。两个非必需社区插件的 npm 包不存在，
  因此未装成功；`artetabot` 仅依赖 API 提供商，实际调用与自恢复验证均不受影响。

## 同批气泡修复

- 业务提交 `395fd62` 统一主聊天回复的 Cream HTML 路径，浏览器失败使用透明 Cream PIL 兜底。
- 相关测试 `66 passed`，Python 3.8 编译通过；ECS 回放群 `491603775` 最新保存的 433 字回复，
  HTML 为 `640×845 / 56410 bytes`，故障兜底为 `640×940 / 53988 bytes`，四角均透明。
- 气泡代码备份：`/opt/arteta_bot/backups/bubble_route_20261212_223746`，本轮不改专用统计图与管理通知。
- 本地截图和测试报告：`artifacts/bubble_route_fix_20261212/`；回放没有向真实 QQ 群发送测试消息。

## 2026-12-16 本机优先、ECS 官 key 兜底

实际对照确认：ECS 的 AgentRouter 请求返回含 WAF/CAPTCHA 标记的 HTML，而相同凭据
在 Windows 返回正常 JSON；除了旧模型名差异，还存在出口相关的防护页问题，不能仅归因
于模型名。本机正确模型为 `deepseek-v4.1-flash`，不是旧的 `deepseek-v4.1-flash-1217`。
ANYROUTER 本机直连发生 TLS 错误、经现有本机代理成功；大肥鱼在 ECS 直连最小请求也
成功，故历史超时不能一律归因为缺代理。WAF 问题应由供应商提供服务器出口白名单处理。

采用方案二，不在 ECS 复制本机代理订阅或安装全局代理：

1. 启用既有 Windows 任务 `ArtetaBot-Magpie-Tunnel`，反向转发仅监听 ECS loopback
   `13425`，目标为本机 Magpie `3425`；继续使用现有 SSH key，不存密码。
2. 用官方 CLI 给 ECS AgentRouter 添加正确模型、同步该组的对应成员；ECS `artetabot`
   以官方 DeepSeek 优先兜底，Windows 组保持原有公益优先，不修改其他本机组。
   这不代表 ECS 的 WAF 已消失；断开本机时通过官 key 保证独立运行。
3. 上传 `deploy/magpie_prefer_local.conf` 到
   `/etc/nginx/conf.d/arteta_magpie_prefer_local.conf`，执行 `nginx -t` 后 reload。
   对外没有新增端口；仅监听 `127.0.0.1:13426`。
4. 先备份 `.env.prod`，将唯一模型网关地址设为
   `ARTETA_MAGPIE_URL=http://127.0.0.1:13426/v1`，保留其他环境字段和运行数据，
   重启 Bot、Dashboard、搜索 bridge。X bridge 不调用模型，无需为此重启。
5. 通过真实本机请求、受控隧道断开时的 ECS 请求、隧道恢复后的请求分别验收，
   查 `/var/log/nginx/arteta_magpie_access.log` 的 upstream 地址以及各自 Magpie 使用记录。

参数、已知限制和自动化验证见 `docs/dev/magpie-local-preference.md`。官 key 的多模态
能力仍以供应商实际支持为准，文本健康不代表图片识别必然可用。

回滚：恢复备份的 `.env.prod` 和 ECS Magpie 配置（通过 CLI 恢复原组顺序及模型列表），
重启上述三个服务，移除本次独立 Nginx 配置后执行 `nginx -t && systemctl reload nginx`。
如不再使用本机优先，再停止并禁用 Windows 隧道任务；ECS Magpie 常驻服务保留。

### 本次验收与备份

- 备份目录 `/opt/arteta_bot/backups/magpie_local_preference_20261216/`，权限 0700；
  包含原 `.env.prod`、Magpie 提供商和 affinity 快照，文件 0600，不进入 Git。
  Magpie 快照仅供对照，恢复配置仍使用官方 CLI，不直接覆盖其内部 JSON。
- Windows 原隧道任务已启用并运行；本机 `artetabot` 组及其他本机 Agent 保持原配置。
- ECS 仅给 AgentRouter 增加正确模型，旧模型仍留在供应商目录；组内使用正确模型，
  官方 DeepSeek 第一、`stays=off`，其余供应商顺序保留。
- 本机优先真实请求约 2.96 秒；停止隧道后 1.72 秒由 ECS `deepseek` 返回 HTTP 200；
  恢复隧道后约 2.69 秒重新使用本机。均未向 QQ 群发消息。
- 生产地址切流后 Dashboard 文本连通性约 2.97 秒、图片连通性约 6.37 秒通过；
  强制工具 schema 调用返回 `report_status`；雅思写作常规回复约 5.88 秒、464 字、
  `finish_reason=stop`。管理 API 路径返回 404。
- ECS 上隔离 Nginx 回归测试 `13 passed`；本地相关测试 `22 passed, 12 skipped`，
  跳过项因 Windows 未安装 Nginx，已在 ECS 隔离环境补跑。Python 3.8 语法检查通过。
- Bot、Dashboard、搜索 bridge 重启后全部 RUNNING，Dashboard HTTP 200，无插件加载失败。
- 已知限制：直接 ECS 图片请求仍会在能力路由后落到较慢的中转，未达到图片独立高可用；
  本轮只确认断开本机后的文本兜底，以及本机在线时的图片识别。

## 2026-12-23 线上 QQ 回复 502

12 月 23 日 14:47 至 14:53，隧道拒绝连接，ECS Magpie 已经选中官方 DeepSeek。
旧 Nginx 在第 25 秒中断请求，Magpie 记录 499。Nginx 同时把兜底节点暂时停用，
Bot 重试遇到 `no live upstreams`，5 至 8 毫秒内就收到 502。

1. 备份 `.env.prod` 和 `/etc/nginx/conf.d/arteta_magpie_prefer_local.conf`。
   本次原件保存在 `/opt/arteta_bot/backups/magpie_reply_502_20261223/`。
2. 安装仓库的 `deploy/magpie_prefer_local.conf`，执行 `nginx -t && systemctl reload nginx`。
   主路等待 25 秒，ECS 单独等待 150 秒。两端不再共用失败计数。
3. 备份并同步 `plugins/arteta_agent/providers/` 下的 `openai_compatible.py` 和
   `chat_completion.py`。出现 502、504 或读取超时时，主聊天重试使用
   `reasoning_effort=none`，首次请求不变。保留已有重试次数，默认重试一次。
4. 在 `.env.prod` 设置 `ARTETA_AGENT_MODEL_CALL_TIMEOUT=185`，保留
   `ARTETA_AGENT_RESPONSE_TIMEOUT=240`。执行 `supervisorctl restart arteta_bot`，
   检查 Bot 启动日志中的超时值和 OneBot 连接。无需重启 Dashboard 或 Magpie。
5. 检查 `/var/log/nginx/arteta_magpie_access.log` 的最终 `status`。
   隧道未连接时，`upstream_status=502 : 200` 且 `status=200` 表示兜底成功。
   用 `arteta` 账户执行 `magpie usage --csv --last 10m`，核对供应商、状态及耗时。

回滚时恢复原 Nginx 文件，检查并重载 Nginx。再按备份还原两个 Python 文件和单个超时字段，
保留后续环境变更并重启 Bot。无需恢复模型组或数据库。
