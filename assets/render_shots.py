#!/usr/bin/env python3
"""Screenshot the assets the way GitHub shows them: each SVG inside an <img>, light and dark.

Needs Playwright with Chromium (pip install playwright && playwright install chromium).

  python3 assets/render_shots.py one FILE.svg OUT.png [--dark] [--reduced] [--width N] [--at-ms T]
  python3 assets/render_shots.py preview [--out assets/_shots]

`preview` renders assets/preview.html in light and dark, at the start and mid-loop.
Chromium does not pass an emulated prefers-reduced-motion into an SVG shown by <img>, so
reduced-motion frames load each SVG as its own document, and the script counts the animations
still running there (it must be 0).
Screenshots go to assets/_shots/, which git ignores.
"""

import argparse
import html
import tempfile
from pathlib import Path

from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
PAGE_BG = {"light": "#ffffff", "dark": "#0d1117"}


def browser_page(playwright, scheme, reduced, width=1280):
    browser = playwright.chromium.launch()
    context = browser.new_context(
        color_scheme=scheme,
        reduced_motion="reduce" if reduced else "no-preference",
        viewport={"width": width, "height": 800},
        device_scale_factor=2,
    )
    return browser, context.new_page()


def wait_images(page):
    page.wait_for_function("[...document.images].every(i => i.complete && i.naturalWidth > 0)")


def one(args):
    scheme = "dark" if args.dark else "light"
    source = Path(args.svg).resolve()
    document = (
        f'<!doctype html><body style="margin:0;padding:16px;background:{PAGE_BG[scheme]}">'
        f'<img id="i" src="{html.escape(source.as_uri())}"'
        f' style="display:block;width:{args.width}px"></body>'
    )
    with sync_playwright() as playwright:
        browser, page = browser_page(playwright, scheme, args.reduced, args.width + 32)
        if args.reduced:
            page.goto(source.as_uri())
            page.wait_for_timeout(args.at_ms)
            print("running animations:", running_animations(page))
            page.locator("svg").first.screenshot(path=args.out)
        else:
            with tempfile.TemporaryDirectory() as folder:
                wrapper = Path(folder) / "one.html"
                wrapper.write_text(document, encoding="utf-8")
                page.goto(wrapper.as_uri())
            wait_images(page)
            page.wait_for_timeout(args.at_ms)
            page.locator("body").screenshot(path=args.out)
        browser.close()
    print(args.out)


def running_animations(page):
    return page.evaluate('document.getAnimations().filter(a => a.playState === "running").length')


def preview(args):
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    url = (HERE / "preview.html").as_uri()
    shots = [
        ("light", 300, "preview-light.png"),
        ("dark", 300, "preview-dark.png"),
        ("light", 3200, "preview-light-mid.png"),
        ("dark", 3200, "preview-dark-mid.png"),
    ]
    with sync_playwright() as playwright:
        for scheme, at_ms, name in shots:
            browser, page = browser_page(playwright, scheme, False)
            page.goto(url)
            wait_images(page)
            page.wait_for_timeout(at_ms)
            page.screenshot(path=str(out / name), full_page=True)
            for section in page.locator("[data-shot]").all():
                section.screenshot(
                    path=str(out / f"{section.get_attribute('data-shot')}-{scheme}-{at_ms}ms.png")
                )
            browser.close()
            print(out / name)
        for scheme in PAGE_BG:
            browser, page = browser_page(playwright, scheme, True)
            for svg in sorted((HERE / "features").glob("*.svg")):
                page.goto(svg.as_uri())
                page.wait_for_timeout(300)
                name = out / f"{svg.stem}-{scheme}-reduced.png"
                page.locator("svg").first.screenshot(path=str(name))
                print(name, "running animations:", running_animations(page))
            browser.close()


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="mode", required=True)
    p_one = sub.add_parser("one")
    p_one.add_argument("svg")
    p_one.add_argument("out")
    p_one.add_argument("--dark", action="store_true")
    p_one.add_argument("--reduced", action="store_true")
    p_one.add_argument("--width", type=int, default=800)
    p_one.add_argument("--at-ms", type=int, default=3000)
    p_preview = sub.add_parser("preview")
    p_preview.add_argument("--out", default=str(HERE / "_shots"))
    args = parser.parse_args()
    one(args) if args.mode == "one" else preview(args)


if __name__ == "__main__":
    main()
