# Source recovery and follow-up evidence

Audit baseline on 16 December 2026: core ae93a2c and upstream a6ef8f8.

| Upstream change | Decision and verification |
| --- | --- |
| 11d0578, follow-up context | Only selected outreach follow-ups get the dossier and original text. Match one sent first step, attempt, content hash, receipt thread, derived wire ID, stored Sent headers, time and ingested body. IMAP Sent can lack a thread ID. Any available thread must agree. Missing proof leaves the existing notes-only draft path available. See test_followup_proof. |
| a23b674, incomplete sites | Add a separate trusted partial review. Screen again at settlement, keep contact checks and admissions atomic and leave coverage open. A completed partial request has its own ledger key. See test_partial_review. |
| c5f05a9 and 83ddf0b, live pause | The source contract already polls before resuming and requires approval for the exact request, once. A blocked source stays blocked. The public file bridge has no runner, lease, pause or remote resume action. See test_prospect_source.py. |
| 0167352, 649a477 and e7cde8a, mailbox evidence | The immutable command ledger and quarantine already reject a changed recipient, missing delivery status or conflicting bounce. Incomplete MIME cannot certify freshness. See test_delivery_report_replay_preserves_evidence_and_holds_conflicts and test_unverified_body_cannot_confirm_opt_out_or_freshness. No provider-specific reconciliation override. |
| 3784d7f and 6ac1f81, research | Existing bounded reviews recheck the active flag, quota, queue, revision and pending request across days. See test_research_batches.py. |
| 30f90b9, 5629bef and f9aa548 | Fixture isolation and standalone worker imports are specific to the original deployment. Core tests use temporary stores, fake mailboxes and packaged imports. |

## Manual export path

For automatic collection see [Ghost Map 2](../ghost-map.md). For manual work, run `sdr ghost`.
Use the public Ghost Map 2 v0.2.0 build. Its ZIP is checked against a pinned SHA-256
before writing a new file. Unzip locally and load the folder in Chrome's developer
mode. Review the extension permissions before use. Export places as JSON.

```text
sdr ghost --download ghost-map.zip
sdr ghost --inspect places.json
sdr ghost --stage places.json --request request.json --data-dir /path/to/private-crm
```

Use a configured store and a request matching the export and today's due market.
Example request for the sample profile, with the date replaced by the local workday:

```json
{"day":"2026-12-14","market":"italy","region":"Emilia-Romagna","segment":"restaurants","query":"osteria","language":"it","attempt":1}
```

The operator supplies the link between search and export. The file cannot prove
area completion or authenticate the collector. Keep exports and reviews private.
Only generic addresses marked found with a same-host source page enter screening.
No PEC, reviews or owner fields are imported. A blocked row rejects the file.
The inspection counts precede CRM screening. Staging saves a review for the normal
research cycle. It neither sends mail nor starts a job. Reviewed admissions can
enter subsequent CRM workflows. Use a new attempt for a new export after settlement.
