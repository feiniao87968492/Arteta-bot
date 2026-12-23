# 本机 Magpie 优先与 ECS 兜底

## 范围

沿用 Magpie 作为唯一模型网关，不在业务代码中直连供应商、不引入新的模型路由实现。
Nginx 按 `deploy/magpie_prefer_local.conf` 依次访问两个网关。

`Bot/Dashboard/bridge → ECS 127.0.0.1:13426 → SSH 13425 → Windows Magpie 3425`

SSH 隧道不存在、连接失败、响应头超时，或主路返回 429、500、502、503、504 时，交给 ECS 常驻 Magpie
`127.0.0.1:3425`。Windows 的 `artetabot` 保持公益优先；ECS 的该组以官 key 优先，
并设 `stays=off`，避免缓存亲和继续黏在先前成功但目前挂起的公益渠道。
两端是独立配置，不能依赖自动同步。

## 安全与行为边界

- 三个端口均仅绑定 loopback；不开放公网 Magpie、代理或管理接口。
- Nginx 只转发 `/v1/models`、`/v1/chat/completions`，其他路径返回 404。
- 认证仍由各自 Magpie 强制执行，两端必须接受 Bot 当前配置的同一网关凭据。
  当前 loopback 使用 `magpie-artetabot`；若启用独立强密钥，须先同步两端再切流。
- 原始 Authorization、请求模型、工具和图片保持不变；不向日志写正文或认证头。
- 每次 HTTP 请求最多访问两端各一次。主路读取超时 25 秒，ECS 独立等待 150 秒，
  连接超时各 2 秒。读取超时限制两次读取之间的空闲时间。线上 Bot 设置
  `ARTETA_AGENT_MODEL_CALL_TIMEOUT=185` 和 `ARTETA_AGENT_RESPONSE_TIMEOUT=240`。
  整轮上限包含工具执行和重试，短超时的自动激活、图片等调用仍受各自客户端限制。
- 主路通过 `error_page ... = @arteta_magpie_ecs` 保留方法、路径和缓冲的 POST 请求体。
  两端各自直连单一地址，避免一次超时导致下一次 Bot 重试遇到 `no live upstreams`。
  ECS 返回的状态直接交给调用方。主路已经受理但尚未返回响应头时可能重复计费，
  此转发方式仅用于无外部工具副作用的模型请求。
- Bot 的 `call_llm_with_tools` 调用 `group/artetabot` 时，首次请求保留默认推理设置。
  如果整条网关链路返回 502、504 或发生读取超时，在原有重试次数内请求
  `reasoning_effort=none`，给生成正文留出时间。模型、消息、工具和权限保持不变。
  已显式指定的推理参数优先。429、其他模型和自动激活调用不触发这项调整。
  该提示能否生效取决于实际模型，整轮剩余时间不足时仍可能超时。
- 已向 Bot 发送 HTTP 响应头/正文后，Nginx 无法无损重放；200 携带错误正文也不重试。
- 本机睡眠/关机时，隧道断开后自动走 ECS；SSH 存活检测最多约 45 秒，期间可能先
  消耗一次 25 秒等待。任务登录启动，不保证本机无人登录时可用。
- 实测 ECS 的官方 DeepSeek 兜底仅确认文本可用；图片请求可能被 Magpie 按模型能力
  跳过该模型、再走其它供应商。当前本机图片链路通过，但 ECS 独立图片链路仍有超时，
  不能承诺本机关机后的图片识别高可用。本轮不私自添加或切换新的视觉供应商。
- 不自动修改代理订阅、其他 Agent 的模型组或全机网络；不尝试绕过供应商 WAF。

## 验证

```bash
python -m pytest tests/test_magpie_prefer_local.py tests/test_arteta_agent_provider.py -q
```

有 Nginx 的 Linux 环境使用隔离临时配置、临时端口和模拟上游验证本机优先、429/5xx、
响应头超时、慢速兜底、超时后立即重试、缺失隧道、双端失败、大 POST 保真和管理路径拒绝。无 Nginx 时仅执行静态边界
检查，其余跳过。线上再通过真实最小请求确认上游地址，不向 QQ 群发送测试消息。

部署与回滚见 `docs/ops/magpie-ecs.md`。未来可以增加细粒度网关凭据隔离、流式完整响应
恢复及长期独立 ECS 代理；本轮不扩大到这些能力。
