# Offline role workflows and scheduler

`stratten_oak.roles.run_role(role_id, context)` runs one bounded deterministic
task. `demo_contexts()` returns separate synthetic contexts for A1–A4. The role
functions have no filesystem, network, shell, credentials or provider interface.
They always label their outputs OFFLINE/DEMO and give zero production quota
credit. The private `decisions`/`artifacts` are not display feeds; only the
enum/numeric `public_summary` may enter the separate sanitized projection.

Career Hunter produces three explained fixture decisions: a verified matching
remote job, a hard location mismatch and a closed posting. A packet is a small
deterministic review draft, not a model-written final resume. Claims link to
current profile fact provenance. Facts expire after90days; unsupported outbound
use preserves an explicit user-input marker. It does not submit applications.

Funding Scout evaluates eligibility PASS/FAIL/UNKNOWN separately, requires current
source evidence and an exact timezone-aware deadline, and avoids inventing a
cutoff for a date-only deadline. Fees, school/email requirements, unknown source
ownership and unsafe requirements block review readiness. Applicant-only writing
rules produce a checklist/manual step instead of impersonation. There is no
award or cash-received inference.

Opportunity Radar keeps qualified leads and plan research separate. Missing
business offer blocks lead matching, while a complete imported arbitrage profile
can still support plan research. Missing arbitrage facts allow only uncounted
general hypotheses. Exact-decimal economics include all declared costs and labor;
the supplied complete research fixture rejects a headline spread erased by
fees/refunds. A second test fixture raises a price enough for VERIFIED_SPREAD,
yet realized profit stays unknown and execution stays unauthorized. Current
matched quote terms, availability, source references, rights and constraints are
required; no role can use a research artifact to create transactions.

Supervisor aggregates verifier events, deduplicates both event and stable result
identifiers, excludes demo/display events, and requires a receipt for confirmed
outcomes. Profiles/drafts never appear in its reports. MRR accepts only explicit
verified active recurring arrangements, using monthly value plus annual/12;
grants, salary, pipeline and spreads are excluded. ROI with zero/missing included
cost is undefined. These are fixture analytics, not financial account access.

## Friday decisions

`TokenTimeScheduler(db_path)` uses broker-owned SQLite. It is not an active daemon
and performs no model calls. Operator-approved targets and verifier quality data
must be supplied; proposed defaults in `config/roles.json` remain disabled.
`checkpoint(now, metrics)` freezes one immutable record per role/local Friday at
15:55America/New_York. The A4 digest count is reconstructed from unique on-time
receipts actually due within the previous Friday15:55 to current Friday15:55
window. Current Friday18:15 cannot satisfy the earlier checkpoint.

`admit(role_id, now)` admits only the first minute of that role's configured
window: A1 16:00–16:30, A2 16:30–17:00, A3 17:00–17:30, A4 17:30–18:00.
This conservative one-minute start grace prevents a catch-up burst after sleep.
A missed start is marked MISSED. Reopening the scheduler interrupts any RUNNING
session and cannot regenerate it. A role/Friday/timezone primary key prevents a
second session after replay. Clock rollback blocks admission pending preflight.

`reserve_call` allows at most two cheap-route calls,3000input and600output tokens
total. It requires an opaque daily-ledger reservation correlation and prevents
its reuse. The trusted broker must validate that reservation and account against
the same role's daily ledger; an arbitrary string is not authentication. Session
budgets never add to daily input/output allowances, and both A3 tracks share A3.
`finish` permits a single final exactly-two-paragraph local artifact. Telegram
delivery remains a separately disabled permission. No missed Friday is replayed.

Leisure rotation is deterministic, with A1/A4 starting arcade, A2 nightclub and
A3 living_room; every next step rotates arcade→nightclub→living_room. Renderer
and model calls are unnecessary for these logical decisions. Real movement,
path collisions, original scene controller ownership and visual legibility are
separate actual-scene staging checks, still pending.

## Pinned timezone data

System Python3.14 lacked IANA tzdata. The exact bundled TZif file was copied from
the locally installed codex-primary-runtime's tzdata2026.5 package; no install or
network request occurred. Only America/New_York is shipped. The scheduler checks
SHA256`d7f2206b3a45989fc9ad63d558922532fa7352280d5f87176bf1db79cb1d1fa9` before
loading with the standard-library ZoneInfo.from_file. Missing or altered data
fails closed. Package license is Apache-2.0; full notices accompany the file in
`config/tzdata/licenses`. Tests cover the2026spring/fall DST transitions. Future
timezone-law updates require reviewed replacement and a new pinned digest.

## Limits of this evidence

Role fixtures use broker-admitted structured evidence attestations. They are not
proof of actual domain ownership, platform permission, freshness, isolation or
source reliability. These pure functions cannot enforce OS/VM isolation. Do not
run them as autonomous host workers or expose them as raw untrusted RPC tools.
The network broker, authentication, independent process identities, secure
imports, external-volume binding and live release gates remain mandatory.
No exact installed OpenClaw release, user profile, live site, real application or
actual Blender binding is established by passing these fixture tests.
