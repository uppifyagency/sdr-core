# Assets

Images for the project README. Every SVG works inside an `<img>` tag: no scripts, no web fonts and no
external files. Each file stays under 50 KB.

## Logo

| File | Use |
|---|---|
| `logo.svg` | Mark and wordmark. Switches its colours with `prefers-color-scheme`. |
| `logo-mark.svg` | Mark only, 32×32 grid. Readable from 16 px (favicon) to 256 px. |
| `logo-light.svg` | Full logo for light backgrounds. |
| `logo-dark.svg` | Full logo for dark backgrounds. |

The mark is a dot inside square brackets. The dot is the model's proposal, and the brackets are the
rules in code around it. The wordmark is drawn as paths, so it looks the same without any font.

To show the right logo for each GitHub theme:

```html
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/logo-dark.svg">
  <img src="assets/logo-light.svg" alt="sdr-core" width="350">
</picture>
```

## Feature animations (`features/`)

Each file explains one feature in an 8-second CSS loop. The SVG's own reduced-motion rule
works when opened directly. Chromium can apply an emulated motion preference to a page
without passing it through to embedded SVG images.

Use a static image by default and opt into animation only when the page matches
`prefers-reduced-motion: no-preference`. Both versions follow the light or dark theme.

```html
<picture>
  <source media="(prefers-reduced-motion: no-preference)" srcset="assets/features/sequence.svg">
  <img src="assets/static/sequence.svg" alt="Three steps share a thread on days 0, 4 and 11.">
</picture>
```

Edit the files in `features/`, then run `python3 assets/static_features.py` to regenerate
`static/`. Run with `--check` to detect stale copies. The generator keeps the base styles
that show the complete diagram when animations are disabled.

| File | What it shows |
|---|---|
| `rules-in-code.svg` | The model proposes four emails. The CRM code reserves one and refuses three: outside the send window, recipient opted out, daily cap reached. |
| `sequence.svg` | Steps 1, 2 and 3 on day 0, day 4 and day 11 in one email thread. Steps go out Mon-Fri 09:00-19:00, and step 3 says it is the last one. |
| `send-caps.svg` | The daily cap ramps up week by week: 15, 25, 35, then 40. The burst limit refuses a fifth step within 10 minutes and gives the time it unlocks. |
| `opt-out.svg` | A "please remove me" reply blocks the address for good. Pending steps stop, the deal closes as lost and later emails are refused. |
| `deal-states.svg` | The deal stages, from discovery to won or lost. Follow-ups go out after 3 and 8 working days, then the deal waits in nurture for 90 days. An opt-out closes it as lost. |
| `research-dossier.svg` | Five axes give a score from 0 to 10. Bands A and B get a first contact, and band C is left out. |
| `lanes.svg` | Each run works one lane: replies, then outreach, then research. With the owner's switch off, no run starts. |
| `blind-bench.svg` | Two drafts, shuffled, subject and body only. A human picks one before the key shows where each came from. |

The facts in the animations come from the CRM rules. The PR that adds these files lists the source of
each fact.

## Tools

| File | Use |
|---|---|
| `check_assets.py` | `python3 assets/check_assets.py`. Checks every SVG for well-formed XML, size under 50 KB, nothing that `<img>` blocks, a reduced-motion rule when animated, and only `.example`, `.test` or `.invalid` addresses. Uses the standard library only. |
| `check_motion.py` | Run `python3 assets/check_motion.py` with Pillow and Playwright installed (`python3 -m playwright install chromium`). Checks image selection and four frames per README image at desktop and mobile widths in both themes and motion modes. Uses local markup and files. |
| `render_shots.py` | Takes screenshots like GitHub shows the images, in light and dark, and counts running animations under reduced motion. Needs Playwright with Chromium. Output goes to `_shots/`, which git ignores. |
| `preview.html` | Every asset on one page. Open it in a browser, then switch the system theme. |
