"""Generate static README images from the feature SVGs. Use --check to detect drift."""

import argparse
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATIC = HERE / "static"


def static_svg(source: Path) -> str:
    """Keep the original base styles, including hidden states and dark mode."""
    prefix, rest = source.read_text(encoding="utf-8").split("<style>")
    css, suffix = rest.split("</style>")
    # The feature sheets use flat keyframe steps and put animation first in a
    # rule. Keep any following declarations (e.g. opacity for alternate labels).
    css = re.sub(r"@keyframes [\w-]+\{(?:[^{}]+\{[^{}]*\})+\}", "", css)
    css = css.replace("@media (prefers-reduced-motion:reduce){*{animation:none!important}}", "")
    css = re.sub(r"\{animation:[^;{}]+;?", "{", css)
    css = re.sub(r"^[.#][\w.,#-]+\{\}$", "", css, flags=re.MULTILINE)
    if re.search(r"keyframes|animation|prefers-reduced-motion", css, re.I):
        raise ValueError(f"Unrecognized motion styles in {source}")
    css = re.sub(r"\n+", "\n", css)
    return f"{prefix}<style>{css}</style>{suffix}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="check without writing files")
    args = parser.parse_args()
    sources = sorted((HERE / "features").glob("*.svg"))
    if not sources:
        raise SystemExit("No feature SVGs found")
    if not args.check:
        STATIC.mkdir(exist_ok=True)
    for source in sources:
        target = STATIC / source.name
        expected = static_svg(source)
        if args.check:
            if not target.is_file() or target.read_text(encoding="utf-8") != expected:
                raise SystemExit(f"Regenerate {target.name} with python3 assets/static_features.py")
        else:
            target.write_text(expected, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
