# Ghost Map 2 in the research lane

The `ghost` command ships with SDR Core. The browser worker uses the public
[Ghost Map 2 v0.2.0 release](https://github.com/uppifyagency/ghost-map-2/releases/tag/v0.2.0).
Install from the checkout in a virtual environment.

```text
python -m pip install '.[ghost]'
python -m playwright install chromium
sdr ghost --setup --data-dir .venv/ghost-check
sdr ghost --check --data-dir .venv/ghost-check
```

Setup downloads the pinned ZIP once. Every launch checks its SHA-256, extracts
a temporary copy and loads the release's service worker through a local module.
The check imports a synthetic website into a fresh browser profile and reads
the JSON export. It does not contact Maps or send mail. The profile is removed
when the worker exits. The ZIP remains in the selected directory.

## Enable collection in a delivery host

Use the private directory of a configured [delivery host](delivery.md). The host
must call `Delivery.cycle(runtime)` with a mailbox binding and research runtime.
The CLI simulation, fake mail directory and standalone queue reader never collect.
The example below matches the sample profile's first Italian slot. Replace the
coordinates, query and profile identifiers with the authorized search scope.
Save the array outside the checkout as `areas.json`.

```json
[
  {
    "market": "italy", "region": "Emilia-Romagna", "segment": "restaurants",
    "query": "osteria", "language": "it", "country": "it",
    "lat": 44.49, "lon": 11.34, "radiusKm": 2, "attempt": 1
  }
]
```

Run `sdr ghost --setup --areas areas.json --data-dir /path/to/private-crm`.
It validates the areas and creates `ghost-map.json` without overwriting an
existing plan. The next eligible research cycle picks it up automatically.
No extension installation in your personal Chrome profile is needed.

- The delivery host controls activation, send windows, fresh mail and quota
  observations. Keep both observed quota windows fresh throughout collection.
  Replies and existing review work take priority. One matching due market,
  suggested region and segment can start per idle research turn.
- Ghost Map searches a circle in an isolated Chromium profile. Only businesses
  observed in that area run enter screening. The CRM filters known, excluded
  and out-of-scope records before selecting sites. The browser visits the selected
  company websites. Only generic email addresses with a matching website source
  can reach admission review.
- A later research turn judges candidates. A complete search can close the slot
  after review. Some failed sites leave the slot open and route eligible failures
  to contact checks. No review directly sends an email.
- A pause, challenge, incomplete area, lost authorization or interrupted process
  leaves a local `ghost-REQUEST.json` hold. The same request cannot start twice.
  Inspect the cause before authorizing a new attempt. An incremented attempt
  creates a new request. Browser sessions do not resume across crashes.
- To disable collection, move `ghost-map.json` out of the store. A running
  collection checks the plan at its next poll. Existing reviews remain available.
  Use `sdr suspend --state-dir /path/to/private-crm` to suspend the whole host.

## Verify the browser and CRM together

With development dependencies installed, set `SDR_GHOST_ZIP` to the absolute path
of the verified ZIP and run `pytest -q tests/test_ghost.py`. The browser test
uses synthetic Maps and website handlers inside the real extension, exercises
IndexedDB, then checks admission and coverage in a temporary CRM.
For offline files, see [manual import and audit](decisions/port-recovery.md).
