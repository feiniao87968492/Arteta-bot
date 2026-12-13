import argparse
import base64
import io
import json
import random
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from PIL import Image
from playwright.sync_api import sync_playwright


ROOT = Path(__file__).resolve().parents[1]
SOURCES = [
    "3A7BFEE1E3C1376F5E40DDBDFDE97C0A.jpg",
    "650AB52C5014391CC9F90343CB76E8FA.jpg",
    "BC04712287FC48DD86FC378229CFF395.jpg",
]
DESIGNS = [
    ("white", "01 · 纯白轻泡"),
    ("cream", "02 · 奶油红线"),
    ("mint", "03 · 薄荷绿泡"),
    ("night", "04 · 深绿夜聊"),
    ("blush", "05 · 浅粉小像"),
]
COPY = {
    "opening": "听着，比赛还没结束。先把阵型站稳，再把节奏拿回来。",
    "explanation": "别急着一脚找前锋。中场靠近一点，边路拉开，丢球后一起反抢。我们要控制比赛，而不是追着球跑。",
    "ending": "保持紧凑，向前压迫。COYG！",
}


def image_uri(path):
    with Image.open(str(path)) as source:
        animated = getattr(source, "n_frames", 1) > 1
        source.seek(0)
        image = source.convert("RGB")
        image.thumbnail((144, 144), Image.Resampling.LANCZOS)
        buffer = io.BytesIO()
        image.save(buffer, format="WEBP", quality=78, method=6)
        data = buffer.getvalue()
        return "data:image/webp;base64," + base64.b64encode(data).decode("ascii"), {
            "source": path.name,
            "source_bytes": path.stat().st_size,
            "thumbnail_bytes": len(data),
            "size": list(image.size),
            "static_frame": animated,
        }


def compress_screenshot(raw, target):
    with Image.open(io.BytesIO(raw)) as source:
        rgba = source.convert("RGBA")
        width, height = rgba.size
        corners = [(0, 0), (width - 1, 0), (0, height - 1), (width - 1, height - 1)]
        assert all(rgba.getpixel(point)[3] == 0 for point in corners)
        opaque = rgba.getchannel("A").getbbox()
        assert opaque
        inside_corners = [
            (opaque[0], opaque[1]), (opaque[2] - 1, opaque[1]),
            (opaque[0], opaque[3] - 1), (opaque[2] - 1, opaque[3] - 1),
        ]
        assert all(rgba.getpixel(point)[3] == 0 for point in inside_corners)
        palette = rgba.quantize(colors=256, method=Image.Quantize.FASTOCTREE)
        palette.save(str(target.with_suffix(".png")), optimize=True)
        rgba.save(str(target.with_suffix(".webp")), format="WEBP", lossless=True, method=6)
        with Image.open(str(target.with_suffix(".png"))) as png:
            alpha = png.convert("RGBA")
            assert all(alpha.getpixel(point)[3] == 0 for point in corners + inside_corners)
        return {
            "width": width, "height": height, "corners_transparent": True,
            "raw_png_bytes": len(raw),
            "png_bytes": target.with_suffix(".png").stat().st_size,
            "lossless_webp_bytes": target.with_suffix(".webp").stat().st_size,
        }


def gallery_html(records):
    cards = []
    for entry in records:
        cards.append(
            '<section><div class="label"><b>{title}</b><span>PNG {size:.1f} KB</span></div>'
            '<a class="preview" href="{theme}.html"><img alt="{title}" src="{theme}.png"></a>'
            '<div class="links"><a href="{theme}.html">查看 HTML · 刷新随机配图</a>'
            '<a href="{theme}.png" download>透明 PNG</a>'
            '<a href="{theme}.webp" download>无损 WebP</a></div></section>'.format(
                title=entry["title"], theme=entry["theme"], size=entry["png_bytes"] / 1024,
            )
        )
    return """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Arteta · 回复气泡五款提案</title><style>
*{box-sizing:border-box}body{margin:0;padding:48px;background:#eeefec;color:#28322e;
font-family:"Microsoft YaHei",sans-serif}header{max-width:1360px;margin:0 auto 28px}
.eyebrow{font-size:12px;letter-spacing:3px;color:#62716a}h1{font-size:32px;margin:10px 0}
header p{font-size:14px;line-height:1.8;color:#66746d}.grid{max-width:1360px;margin:auto;
display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:24px}
section{background:#fff;border:1px solid #dce1da;border-radius:20px;overflow:hidden}
.label{padding:18px 22px;display:flex;justify-content:space-between;align-items:center}
.label b{font-size:17px}.label span{font-size:12px;color:#69756e}
.preview{display:flex;min-height:330px;align-items:center;justify-content:center;
padding:8px;background-color:#f4f4f1;background-image:linear-gradient(45deg,#e5e8e3 25%,transparent 25%),
linear-gradient(-45deg,#e5e8e3 25%,transparent 25%),linear-gradient(45deg,transparent 75%,#e5e8e3 75%),
linear-gradient(-45deg,transparent 75%,#e5e8e3 75%);background-size:20px 20px;
background-position:0 0,0 10px,10px -10px,-10px 0}
.preview img{width:100%;height:auto;display:block}.links{display:flex;gap:18px;padding:16px 22px}
.links a{font-size:12px;color:#506558;text-decoration:none}.links a:hover{text-decoration:underline}
@media(max-width:800px){body{padding:20px}.grid{grid-template-columns:1fr}.links{flex-wrap:wrap}}
</style><header><div class="eyebrow">ARTETA · REPLY BUBBLES / 2026.12</div>
<h1>只留回复，把它放进气泡。</h1>
<p>五款同文案对比 · 四角真实透明 · 三张素材随机选一张 · 配图静态压缩<br>
棋盘格仅用于展示透明区域，不会出现在实际发送的图片中。尚未替换线上模板。</p></header>
<main class="grid">""" + "".join(cards) + "</main></html>"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=ROOT / "artifacts/reply_bubbles_20261212")
    parser.add_argument("--source-dir", type=Path, default=ROOT / "artifacts")
    parser.add_argument(
        "--browser", default=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    )
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    images, image_reports = zip(*(image_uri(args.source_dir / name) for name in SOURCES))
    template = Environment(
        loader=FileSystemLoader(str(ROOT / "designs/reply_bubbles")),
        autoescape=select_autoescape(["html"]),
    ).get_template("template.html")
    choices = [0, 1, 2, 0, 1]
    random.Random(1212).shuffle(choices)
    records = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=args.browser, headless=True)
        page = browser.new_page(viewport={"width": 640, "height": 850}, device_scale_factor=1)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        for (theme, title), selected in zip(DESIGNS, choices):
            html = template.render(theme=theme, title=title, image=images[selected], images=list(images), **COPY)
            path = output / (theme + ".html")
            path.write_text(html, encoding="utf-8")
            page.goto(path.as_uri() + "?fixed=1")
            page.evaluate("window.__READY__")
            height = page.evaluate("document.body.getBoundingClientRect().height")
            page.set_viewport_size({"width": 640, "height": int(height + 1)})
            assert not page.evaluate("document.body.scrollWidth > 640")
            raw = page.locator("body").screenshot(omit_background=True, animations="disabled")
            record = {"theme": theme, "title": title, "source": SOURCES[selected]}
            record.update(compress_screenshot(raw, output / theme))
            record["html_bytes"] = len(html.encode("utf-8"))
            records.append(record)
            page.goto(path.as_uri())
            page.evaluate("window.__READY__")
            assert page.locator(".sticker").get_attribute("src") in images
        assert not errors, errors
        gallery = output / "index.html"
        gallery.write_text(gallery_html(records), encoding="utf-8")
        page.set_viewport_size({"width": 1480, "height": 1100})
        page.goto(gallery.as_uri())
        page.evaluate("Promise.all(Array.from(document.images, image => image.decode()))")
        page.screenshot(path=str(output / "comparison.png"), full_page=True)
        page.set_viewport_size({"width": 390, "height": 844})
        assert not page.evaluate("document.documentElement.scrollWidth > innerWidth")
        browser.close()
    report = {"designs": records, "assets": list(image_reports), "page_errors": errors}
    (output / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=True))


if __name__ == "__main__":
    main()
