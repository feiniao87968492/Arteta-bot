# 回复气泡设计稿

设计稿用于选定 Cream 奶油红线方案。已完成接入正式 Markdown 渲染链路；
Bot、Dashboard Bot Chat、Agent Markdown 图片输出共用新样式。

## 预览

```powershell
python tools/preview_reply_bubbles.py
Start-Process artifacts/reply_bubbles_20261212/index.html
```

默认使用本机 Chrome；可通过 `--browser` 指定 Chromium 可执行文件。
依赖现有 Jinja2、Pillow 和 Playwright；本地素材来自 `artifacts/`，不提交素材到 Git。
需要支持 `Image.Resampling`、`Image.Quantize` 的 Pillow 版本。

模板位于 `designs/reply_bubbles/template.html`。五款均去掉原头图、多层框线、
纸张背景，只保留正文、重点字和一张随机配图。HTML 刷新时从三张素材中等概率选择；
`?fixed=1` 固定预览配图，便于同版复核。文字不删减、不截断，压缩指编码体积。

输出目录包含五张独立透明 PNG、五张无损 WebP、五份可独立打开的 HTML、
`index.html` 总览、`comparison.png` 对比图及 `report.json` 验证数据。
总览中的棋盘格只是透明背景示意，不进入单张回复图片。

## 方案与体积

以下为本轮相同示例正文、640px 宽、1 倍截图的实际结果，不是任意长文的固定上限。

| 编号 | 风格 | 配图布局 | 透明 PNG |
|---|---|---|---|
| 01 | 纯白轻泡 | 正文右侧浮动小图 | 18.4 KiB |
| 02 | 奶油红线 | 首段左侧圆角小图 | 17.4 KiB |
| 03 | 薄荷绿泡 | 结尾右侧小图 | 16.9 KiB |
| 04 | 深绿夜聊 | 右下独立小图 | 19.3 KiB |
| 05 | 浅粉小像 | 开头圆形小像 | 15.4 KiB |

素材最长边缩至 144px，编码为 WebP，各约 2.5–3.3 KB。
第三张虽以 `.jpg` 命名，实际上是 135 帧 GIF；设计稿提取首帧，避免引入 2.78 MB 动图。
预览截图使用 256 色优化 PNG，正文与配图一并压缩；体积比原始截图约小 70%。

正式运行时浏览器使用 640px、1 倍像素密度，背景透明；256 色优化只在小于
原截图时采用，否则保留无损原截图。三张静态配图均为最长边 144px 的 WebP，
约 2.5–3.3 KB；缓存 data URI，逐次随机选择。缺少素材时正文仍可正常渲染。
Markdown、公式、语法高亮、表格、工具图片均保留。

KaTeX 0.16.10、highlight.js 11.9.0 与 marked 15.0.12 静态资源、字体及授权文件
随仓库本地维护，总计约 764 KB，不依赖 ECS 访问 CDN。
浏览器请求经本地路由提供资源，不开放 HTTP 服务端口。

`full` 与 `compact` 参数继续兼容，两者均使用 Cream。普通正文宽度 640px，
长代码自动折行，宽公式按实际宽度扩展画布，不裁切公式。长文完整输出为纵向图片，
不新增分页策略。旧 PIL 战术板是 HTML 渲染失败时的既有 fallback，保持不变；
独立图表、战术板和其它工具图片也不改样式。

## 验证与定稿边界

`tests/test_arteta_render.py` 对三种贴图、资源路由、随机素材、透明压缩及失败
清理执行检查。隔离浏览器预览覆盖普通回复、公式/代码/表格、80 段长文、
宽公式、宽代码、Markdown 内嵌工具图片；检查无网络运行、透明四角和无横溢出。

ECS 的 Python 3.8.10、Pillow 10.4、Chromium 130 已在隔离目录完成六类
真实渲染预检；短回复 `640×331`、17,488 bytes，公式/代码/表格样例约 22 KB。
这不是所有回复的固定体积上限。原生 PNG 透明通道已通过检查，QQ 客户端的
最终显示效果需要通过实际群聊回复观察。

设计稿总览、透明 PNG、WebP 与本机预览输出留在
`artifacts/reply_bubbles_20261212/`，不上传到生产工作目录。
