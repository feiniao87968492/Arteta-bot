# Magpie 路由接入运维

Dashboard 只保留服务连通性测试，不能编辑密钥或应用重启。供应商 key、
回退顺序与可用模型统一在 Magpie 的既有 `artetabot` 路由组维护。
本次不会修改该路由组，也不会覆盖生产 `.env.prod` 或任何运行数据。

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

ECS 的 `127.0.0.1` 指 ECS 自己，不是运行 Windows Magpie 的电脑。
上线前必须选择 ECS 可达的网关部署或隧道；仅提交代码不会建立此连接。
如使用 Windows 到 ECS 的 SSH 反向隧道，可以由运维单独运行：

```powershell
ssh -N -R 127.0.0.1:13425:127.0.0.1:3425 arteta
```

ECS 的网关地址设为 `http://127.0.0.1:13425/v1`。隧道绑定 loopback，
不公开 Magpie 端口。Windows 休眠、Magpie 退出或 SSH 断开都会影响可用性；
长期服务应使用稳定的网关及连接维护方式。本次没有启动隧道或修改生产配置。

## 故障定位与回滚

- 模型目录没有 `group/artetabot`：检查地址、路由组状态及网关 key 的模型权限。
- 文本成功但图片失败：检查该路由组的图片能力路由；应用不会绕过 Magpie
  私自直连 SiliconFlow。
- 401/403：检查网关凭据和模型权限；供应商密钥在 Magpie 后台检查。
- 超时：检查连接与路由组上游；`VISION_TIMEOUT` 仍控制正常图片识别请求。
- 生图失败：检查独立 `IMAGE_*`，与本次非生图路由迁移分开定位。

回滚时还原代码及前端构建并重启进程；旧供应商环境字段未自动清除，
可按原部署备份恢复。没有数据库迁移。
