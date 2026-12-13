# Cream 回复气泡上线记录

## 2026-12-12 20:04 ECS 增量部署

- 业务提交：`9ce962ecd89cb3e3834c6151bc943cd3b0d361fd`，
  已推送 `origin/feat/chromadb-memory`。
- 远端目录：`/opt/arteta_bot/`。
- 备份：`/opt/arteta_bot/backups/cream_20261212_200413/`。
- 更新 35 个运行文件：HTML 模板、渲染器、三张压缩 WebP、
  Markdown/公式/高亮库、字体及依赖授权文件；逐文件 SHA-256 校验通过。
- 只重启 `arteta_bot` 和 `arteta_dashboard`。未重启 NapCat，
  未修改 `.env.prod`、prompt、SQLite、Chroma 或全局电源状态。
- 两个进程 `RUNNING`；全局电源为开启，QQ WebSocket 已重连。
  Dashboard 公网端口 8765 返回 HTTP 200。

## 验证结果

- 本机相关测试：69 passed；Python 3.8 语法检查通过。
- ECS Python 3.8.10 / Pillow 10.4 / Chromium 130 在隔离目录预检，
  部署后从正式目录重新执行全部六类真实 HTML 渲染检查。
- 六类：短回复、Markdown/公式/代码/表格、80 段长文、宽公式、宽代码、
  内嵌工具图片；均在禁网浏览器上下文运行成功，无页面脚本错误、无横向裁切，
  PNG 四角透明，三个前端库均成功加载。
- ECS 短回复示例：`640×331`、17,488 bytes；正文未删减。
- 原 PIL fallback、独立图表和战术板保持原状。QQ 客户端显示透明圆角
  尚需实际群聊回复观察；本轮没有代用户发送群消息。

结果报告在备份目录的 `deployment-result.json`，本地副本为
`artifacts/reply_bubbles_20261212/deployment-result.json`。
ECS 渲染预览的本地副本为
`artifacts/reply_bubbles_20261212/deployed-cream.png`。

## 回滚

备份同时保存原运行文件、哪些文件此前不存在的记录，以及回滚脚本。
回滚仅恢复本轮文件并重启两个服务，不还原或覆盖业务数据。

```bash
ssh arteta "/opt/arteta_bot/venv/bin/python /opt/arteta_bot/backups/cream_20261212_200413/deploy_cream.py rollback /opt/arteta_bot/backups/cream_20261212_200413"
```

回滚后检查 `supervisorctl status arteta_bot arteta_dashboard` 及 Bot QQ 连接。

## 后续维护

再次部署时，渲染器、模板、三张 `assets/render/arteta_*.webp` 与完整
`assets/render/vendor/` 应一并上传。只改模板或漏传 vendor 资源会使部分
Markdown 能力降级，不应依赖公网 CDN 恢复。
Magpie 模型路由与本机隧道没有变动，依旧按既有运维文档维护。
