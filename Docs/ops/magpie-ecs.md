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
