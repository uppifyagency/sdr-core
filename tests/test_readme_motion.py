"""Keep the static fallback in sync even on CI runners without a browser."""

import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_static_diagrams_are_current():
    subprocess.run([sys.executable, "assets/static_features.py", "--check"], cwd=ROOT, check=True)


def test_animation_requires_explicit_no_preference():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    features = {p.name for p in (ROOT / "assets/features").glob("*.svg")}
    pictures = re.findall(r"<picture>.*?</picture>", readme, re.S)
    assert len(pictures) == len(features) > 0
    for markup in pictures:
        # The README uses HTML void elements. Close them for the XML parser.
        picture = ET.fromstring(re.sub(r"<(source|img) ([^>]+)>", r"<\1 \2/>", markup))
        source, image = picture
        assert source.tag == "source"
        assert source.get("media") == "(prefers-reduced-motion: no-preference)"
        assert image.tag == "img" and image.get("alt", "").strip()
        name = Path(image.attrib["src"]).name
        features.remove(name)
        assert image.get("src") == f"assets/static/{name}"
        assert source.get("srcset") == f"assets/features/{name}"
