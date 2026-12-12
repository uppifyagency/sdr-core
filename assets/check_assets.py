#!/usr/bin/env python3
"""Check every SVG under assets/: well-formed, under 50 KB, safe in <img>, motion that can stop.

Usage: python3 assets/check_assets.py    (exit 1 on any failure; standard library only)
"""

import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

HERE = Path(__file__).resolve().parent
SVG_NS = "{http://www.w3.org/2000/svg}"
MAX_BYTES = 50 * 1024
# GitHub shows README images through <img>: scripts, embedded HTML and external files never load.
FORBIDDEN_TAGS = {
    "script",
    "foreignObject",
    "image",
    "iframe",
    "animate",
    "animateTransform",
    "animateMotion",
    "set",
}
EXTERNAL_REF = re.compile(r'(?:href|src)\s*=\s*["\'](?!#)|url\(\s*["\']?(?!#)|@import', re.I)
# The universal selector stops every animation, so no element can keep moving under reduced motion.
REDUCED_MOTION = re.compile(
    r"@media\s*\(\s*prefers-reduced-motion\s*:\s*reduce\s*\)\s*\{\s*\*\s*\{[^}]*animation\s*:\s*none",
    re.S,
)
EMAIL = re.compile(r"[\w.+-]+@([\w-]+(?:\.[\w-]+)+)")
DOMAIN = re.compile(r"(?<![\w.@-])(?:[a-z0-9-]+\.)+[a-z]{2,}\b", re.I)
RESERVED_TLDS = (".example", ".test", ".invalid")


def problems(path):
    data = path.read_bytes()
    text = data.decode("utf-8")
    if len(data) >= MAX_BYTES:
        yield f"{len(data)} bytes, limit {MAX_BYTES}"
    try:
        root = ET.fromstring(data)
    except ET.ParseError as error:
        yield f"not well-formed XML: {error}"
        return
    if root.tag != SVG_NS + "svg":
        yield f"root is {root.tag}, expected an svg element in the SVG namespace"
    if not root.get("viewBox"):
        yield "no viewBox"
    if root.find(SVG_NS + "title") is None:
        yield "no <title> for screen readers"
    for element in root.iter():
        name = element.tag.removeprefix(SVG_NS)
        if name in FORBIDDEN_TAGS:
            yield f"forbidden <{name}>"
        if any(attribute.startswith("on") for attribute in element.attrib):
            yield f"event handler on <{name}>"
    if EXTERNAL_REF.search(text):
        yield "external reference (href, url() or @import to something other than #id)"
    if "@keyframes" in text and not REDUCED_MOTION.search(text):
        yield "animated without @media (prefers-reduced-motion: reduce) { * { animation: none } }"
    for match in EMAIL.finditer(text):
        if not match.group(1).lower().endswith(RESERVED_TLDS):
            yield f"real-looking email address {match.group(0)}"
    for match in DOMAIN.finditer(text):
        if match.group(0).lower() != "www.w3.org" and not match.group(0).lower().endswith(
            RESERVED_TLDS
        ):
            yield f"real-looking domain {match.group(0)}"


def main():
    svgs = sorted(HERE.rglob("*.svg"))
    if not svgs:
        print("no SVG found under", HERE)
        return 1
    failed = 0
    for path in svgs:
        found = list(problems(path))
        animated = "@keyframes" in path.read_text(encoding="utf-8")
        label = "animated" if animated else "static"
        status = "FAIL" if found else "ok"
        print(f"{status:4} {path.relative_to(HERE)!s:36} {path.stat().st_size:6d} B  {label}")
        for problem in found:
            print("       -", problem)
        failed += bool(found)
    print(f"{len(svgs) - failed}/{len(svgs)} SVG files pass")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
