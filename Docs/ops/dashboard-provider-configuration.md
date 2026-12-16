# Magpie 路由接入运维

Dashboard 只保留服务连通性测试，不能编辑密钥或应用重启。供应商 key、
回退顺序与可用模型统一在 Magpie 的既有 `artetabot` 路由组维护。
部署不修改该路由组；生产 `.env.prod` 先备份，再仅更新网关地址，
保留其他配置及运行数据。

## 配置与部署

1. 在运行 Bot/Dashboard 的机器上确认能访问提供 `group/artetabot` 的 Magpie。
   本机默认地址为 `http://127.0.0.1:3425/v1`。
2. 部署者在 Bot、Dashboard、搜索 bridge 实际读取的环境中设置
   `ARTETA_MAGPIE_URL`；需要认证时设置 `ARTETA_MAGPIE_API_KEY`。
   不将真实网关密钥放入 Git、日志或文档。
3. 生图保留原 `IMAGE_*`。足球数据与抓取 bridge 的服务认证保留，
   不将这些非模型协议请求发送到 `/chat/completions`。
4. 上传运行时改动（包括 `plugins/arteta_model_gateway.py`）并构建前端。
   保留 SQLite、Chroma、prompt、`.env.prod` 和其他运行时数据。
5. 按常规运维流程重启受影响进程；进入 Dashboard“服务连通性”，
   分别测试文本和图片识别，再验证生图、数据和抓取服务。
6. 旧 `/validate`、`/apply` 应返回 404/405，页面不应再出现密钥输入、
   应用或自动重启按钮。

## ECS 与本机 Magpie

> 2026-12-16：当前生产地址更新为 `http://127.0.0.1:13426/v1`，经 Nginx 优先
> 使用 Windows Magpie SSH 隧道，隧道失效/慢响应时退回 ECS 常驻 Magpie（官 key 优先）。
> 不开放公网端口。配置、验收与回滚见 [ECS 常驻 Magpie](magpie-ecs.md#2026-12-16-本机优先ecs-官-key-兜底)。
> 后文 12 月 12 日的“隧道已停用”仅是当时的部署记录。

> 2026-12-12：ECS 已部署独立 Magpie 系统服务，正式地址为
> `http://127.0.0.1:3425/v1`，不再依赖下述 Windows 反向隧道。
> 服务部署、自动重启及回滚说明见 [ECS 常驻 Magpie](magpie-ecs.md)。下述隧道仅作为历史记录。

ECS 的 `127.0.0.1` 指 ECS 自己，不是运行 Windows Magpie 的电脑。
上线前必须选择 ECS 可达的网关部署或隧道；仅提交代码不会建立此连接。
如使用 Windows 到 ECS 的 SSH 反向隧道，可以由运维单独运行：

```powershell
ssh -N -R 127.0.0.1:13425:127.0.0.1:3425 arteta
```

ECS 的网关地址设为 `http://127.0.0.1:13425/v1`。隧道绑定 loopback，
不公开 Magpie 端口。Windows 休眠、Magpie 退出或 SSH 断开都会影响可用性；
长期服务应使用稳定的网关及连接维护方式。

仓库提供 `deploy/maintain_magpie_tunnel.ps1`：SSH 每 15 秒检测连接，
连续三次无响应后退出，脚本等待 10 秒重连；远端转发失败时也会退出重试。
该脚本仅维护隧道，不启动 Magpie，不更改路由组。

### 2026-12-12 ECS 部署记录

- 已部署业务版本：`17d1191223dc2703dfba9b0c1ed6c21551042615`。
  按远端文件校验结果增量更新 30 个代码及前端文件，移除旧
  `provider_config_service.py`，未执行数据库迁移。
- 备份：`/opt/arteta_bot/backups/magpie_20261212_185558/`。
  包含被替换代码、完整旧前端、原 `.env.prod` 和回滚脚本。
- `.env.prod` 仅更新 `ARTETA_MAGPIE_URL=http://127.0.0.1:13425/v1`。
  已逐项确认原有其他环境字段（包括全部 `IMAGE_*`）保持原值。
- Windows 已安装当前用户登录时启动的计划任务 `ArtetaBot-Magpie-Tunnel`，
  当前正在运行；脚本副本及日志位于 `%LOCALAPPDATA%\ArtetaBot\`。
  任务使用现有 SSH `arteta` 别名和密钥，不保存服务器密码。
- `arteta_bot`、`arteta_dashboard`、`arteta_groksearch_bridge`、
  `arteta_x_fetch_bridge` 均已重启并处于 `RUNNING`；核心插件成功加载。
- Dashboard 公网端口 8765 返回 HTTP 200，已加载新前端；
  六项真实连通性测试全部通过：文本、图片识别、生图模型目录、足球数据、
  搜索桥接、X bridge。生图检查未生成图片。
- 未登录访问敏感测试接口返回 401，测试请求夹带配置字段返回 422；
  旧密钥、应用、验证及重启接口返回 404/405。
- QQ 端未完成收发验收：NapCat 日志显示部署前的 15:54 已登录失败并等待扫码，
  本轮没有更改 QQ 账号或重启 NapCat。

本机需要保持开机、登录且 Magpie 正在运行。计划任务可恢复 SSH 断线，
不能消除本机休眠、关机、退出登录或 Magpie 退出的影响。

本机查看、重启隧道任务：

```powershell
Get-ScheduledTask -TaskName ArtetaBot-Magpie-Tunnel
Start-ScheduledTask -TaskName ArtetaBot-Magpie-Tunnel
Get-Content "$env:LOCALAPPDATA\ArtetaBot\magpie-tunnel.log" -Tail 20
```

部署验收报告存放于 ECS
`/tmp/arteta-magpie-17d1191/verification.json` 及部署备份目录的
`verification.json`，本地副本为 `artifacts/magpie/ecs-verification.json`。

## 故障定位与回滚

- 模型目录没有 `group/artetabot`：检查地址、路由组状态及网关 key 的模型权限。
- 文本成功但图片失败：检查该路由组的图片能力路由；应用不会绕过 Magpie
  私自直连 SiliconFlow。
- 401/403：检查网关凭据和模型权限；供应商密钥在 Magpie 后台检查。
- 超时：检查连接与路由组上游；`VISION_TIMEOUT` 仍控制正常图片识别请求。
- 生图失败：检查独立 `IMAGE_*`，与本次非生图路由迁移分开定位。

回滚时还原代码及前端构建并重启进程；旧供应商环境字段未自动清除，
可按原部署备份恢复。没有数据库迁移。

本次部署可直接使用备份中的脚本恢复代码、前端及 `.env.prod`，并重启四个服务：

```bash
ssh arteta "/opt/arteta_bot/venv/bin/python /opt/arteta_bot/backups/magpie_20261212_185558/deploy_ecs_incremental.py rollback /opt/arteta_bot/backups/magpie_20261212_185558"
```

回滚完成后如不再需要隧道，可在 Windows 执行
`Disable-ScheduledTask -TaskName ArtetaBot-Magpie-Tunnel` 和
`Stop-ScheduledTask -TaskName ArtetaBot-Magpie-Tunnel`。
