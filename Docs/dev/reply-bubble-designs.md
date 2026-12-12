# 回复气泡设计稿

2026-12-12 的五款 HTML 设计稿仅用于选择视觉方向，尚未修改
`templates/arteta_render.html`、`plugins/arteta_render.py` 或线上模板。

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
截图使用 256 色优化 PNG，正文与配图一并压缩；本轮比原始截图减小约 70%。
无损 WebP 也一并提供，但本轮体积高于优化后的 PNG，因此预览默认展示 PNG。

## 验证与定稿边界

预览脚本检查图片加载、浏览器脚本错误、正文横向溢出、390px 宽总览布局，
并验证画布四角和气泡外接矩形四角的 alpha 均为零（PNG 压缩前后都检查）。

定稿后再把选定样式接入真实 Markdown 渲染链路，保留公式、代码、表格与
工具图片能力，并验证长文分页、PNG 色彩精度、QQ 发送透明通道和线上字体。
本轮不改变业务回复、权限、模型调用和正式渲染行为，不部署设计稿到 ECS。
