"""Check the README's actual image sources and rendered frames in Chromium."""

import html
import io
import re
import tempfile
import time
from pathlib import Path

from PIL import Image
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
FEATURES = {p.name for p in (ROOT / "assets/features").glob("*.svg")}


def image_page(readme):
    # Keep picture elements intact. Convert plain Markdown images (including the logo).
    images = re.findall(r"<picture>.*?</picture>|!\[[^\]]*\]\(assets/[^)]+\.svg\)", readme, re.S)
    markup = re.sub(
        r"!\[([^\]]*)\]\((assets/[^)]+\.svg)\)",
        lambda m: f'<img alt="{html.escape(m[1])}" src="{m[2]}">',
        "\n".join(images),
    )
    return (
        '<!doctype html><meta name="viewport" content="width=device-width">'
        f'<base href="{ROOT.as_uri()}/">'
        "<style>:root{color-scheme:light dark}body{margin:0}"
        "img{display:block;max-width:100%;margin-bottom:4px}</style>" + markup
    )


def check(browser, url, width, theme, motion):
    # Keep every image visible. Chromium can suspend offscreen SVG animations.
    page = browser.new_page(
        viewport={"width": width, "height": 4800 if width > 800 else 2300},
        is_mobile=width == 390,
        color_scheme=theme,
        reduced_motion=motion,
    )
    page.goto(url)
    start = time.monotonic()
    images = page.evaluate("""[...document.images].map(i => ({
        src: i.currentSrc, alt: i.alt, loaded: i.complete && i.naturalWidth > 0,
        box: [0, i.offsetTop, i.width, i.offsetTop + i.height]
    }))""")
    assert len(images) == 1 + len(FEATURES)
    assert all(i["loaded"] and i["alt"].strip() and i["box"][2] <= width for i in images)
    assert images[0]["src"] == (ROOT / "assets/logo.svg").as_uri()
    assert images[0]["alt"] == "sdr-core"
    animated = motion == "no-preference"
    folder = ROOT / "assets" / ("features" if animated else "static")
    selected = {i["src"] for i in images[1:]} == {(folder / name).as_uri() for name in FEATURES}
    frames = []
    for seconds in (0.3, 1.6, 3.2, 6.4):
        time.sleep(max(0, start + seconds - time.monotonic()))
        shot = Image.open(io.BytesIO(page.screenshot()))
        frames.append([shot.crop(i["box"]).tobytes() for i in images])
    page.close()
    changed = [len(set(samples)) > 1 for samples in zip(*frames, strict=True)]
    print(
        width,
        theme,
        motion,
        f"sources={selected} moving={sum(changed[1:])}/{len(FEATURES)}",
        f"logo_moving={changed[0]}",
        flush=True,
    )
    return selected and not changed[0] and all(value == animated for value in changed[1:])


def main():
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
        wrapper = Path(tmp) / "images.html"
        wrapper.write_text(
            image_page((ROOT / "README.md").read_text(encoding="utf-8")), encoding="utf-8"
        )
        browser = pw.chromium.launch()
        print("Chromium", browser.version)
        results = [
            check(browser, wrapper.as_uri(), width, theme, motion)
            for width in (1024, 390)
            for theme in ("light", "dark")
            for motion in ("no-preference", "reduce")
        ]
        browser.close()
        if not all(results):
            raise SystemExit("Unexpected image selection or motion")


if __name__ == "__main__":
    main()
