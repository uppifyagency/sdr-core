"""Generate an offline ballot. Give the reviewer only review.html."""

import json
import secrets
from html import escape
from pathlib import Path

from .model import Draft

_HEADER = """<!doctype html>
<html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Email review</title>
<style>
* {box-sizing:border-box}
body {margin:0 auto;padding:0 4% 5rem;max-width:1220px;background:#f6f6f0;
      color:#183430;font:16px/1.55 system-ui;overflow-wrap:anywhere}
header, aside {display:flex;align-items:center;gap:12px;flex-wrap:wrap}
header {position:sticky;top:0;background:#f6f6f0;padding:16px 0;border-bottom:1px solid #cdd7cf}
strong, small {text-transform:uppercase;letter-spacing:.13em;font:bold 13px monospace;color:#12695c}
output {margin-left:auto;font-size:14px}
button {border:0;border-radius:6px;padding:12px 16px;font:bold 14px system-ui;
        background:#12695c;color:white;cursor:pointer}
button:disabled {background:#dce4df;color:#50635f;cursor:default}
h1 {font:normal clamp(32px,4vw,54px) Georgia,serif;letter-spacing:-.03em;margin:40px 0 8px}
p {margin:0;color:#50635f}
fieldset {border:0;min-width:0;margin:36px 0 0;padding:0}
legend {font-weight:600;margin-bottom:12px;padding:0}
small {margin-right:12px}
section {display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:18px}
label {background:white;border:2px solid #dde4de;border-radius:12px;cursor:pointer;
       padding:clamp(16px,2.4vw,32px)}
label:hover {border-color:#82b5a4}
label:has(:checked) {border-color:#12695c;background:#f1fff8}
aside {font-weight:600;color:#12695c}
input {accent-color:#12695c;width:20px;height:20px;margin:0}
h2 {font-size:19px;border-bottom:1px solid #dde4de;padding-bottom:16px}
article {white-space:pre-wrap}
@media (max-width:720px) {section {grid-template-columns:100%} strong {display:none}}
</style>
<header><strong>Email review</strong><output></output>
<button disabled>Download answers</button></header>
<h1>Which email would you send?</h1>
<p>Pick one draft per prospect. Download your answers before closing this page.</p>
"""

_FOOTER = """<script>
const button = document.querySelector("button");
const count = document.querySelectorAll("fieldset").length;
function update() {
  const picks = document.querySelectorAll("input:checked");
  document.querySelector("output").textContent = picks.length + " of " + count + " selected";
  button.disabled = picks.length !== count;
}
document.addEventListener("change", update);
window.addEventListener("pageshow", update);
button.onclick = () => {
  const picks = document.querySelectorAll("input:checked");
  if (picks.length !== count) return;
  const votes = Object.fromEntries(Array.from(picks, el => [el.name, el.value]));
  const link = document.createElement("a");
  link.href = "data:application/json;charset=utf-8," + encodeURIComponent(JSON.stringify(votes));
  link.download = "answers.json";
  link.click();
};
</script></html>
"""


def _card(pair: str, side: str, draft: Draft) -> str:
    return (
        f'<label><aside><input type="radio" name="{pair}" value="{side}">Draft {side}</aside>'
        f"<h2>{escape(draft.subject)}</h2><article>{escape(draft.body)}</article></label>"
    )


def prepare(base: dict[str, Draft], new: dict[str, Draft], out: Path) -> None:
    rng = secrets.SystemRandom()
    prospects = list(base)
    rng.shuffle(prospects)
    sides = list("AB" * (len(base) // 2))
    if len(base) % 2:
        sides.append(rng.choice("AB"))
    rng.shuffle(sides)
    key = {}
    sections = []
    for index, (domain, side) in enumerate(zip(prospects, sides, strict=True), 1):
        pair = secrets.token_hex(16)
        key[pair] = side
        a, b = (new[domain], base[domain]) if side == "A" else (base[domain], new[domain])
        sections.append(
            f"<fieldset><legend><small>Pair {index:02}</small>{escape(domain)}</legend>"
            f"<section>{_card(pair, 'A', a)}{_card(pair, 'B', b)}</section></fieldset>"
        )

    out.mkdir(parents=True, mode=0o700)
    (out / "key.json").write_text(json.dumps(key, indent=2), encoding="utf-8")
    (out / "review.html").write_text(_HEADER + "\n".join(sections) + _FOOTER, encoding="utf-8")
