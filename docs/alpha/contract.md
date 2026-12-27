# Office Alpha integration record

Intake on 2026-12-10 used main 80889ab, native engine 599d150 (#1), technology watch a42f1e2 (#2), Office Git 3db368f (#3) with comment 7581134460, and mandate 478ccfb. All three PR heads are ancestors of this integration branch. The two-desk suite passed 20 tests on main and 31 after importing the inputs. Original benchmarks remain immutable.

## Backend scope

The product owner confirmed on 2026-12-12 that Prytaneia is backend only. This supersedes the user interface requirements in the original Alpha brief. A4 covers authenticated API operations and A6 covers workload and recovery. The service provides no web pages, static assets or desktop client. Provisioning and diagnostic commands are for operators. Application clients supply requests and never decide access. See the [API](api.md) and [current acceptance criteria](acceptance.md).

## Contract and threat model

Central alone owns an exclusive SQLite database. Immutable local bytes precede a database reference. All publications use an expected head. Upload creates a private draft, review records an explicit decision, publish and restore append versions. A grant authorizes one action on one document. The caller has no implicit right to browse a colleague's files. Only registered members can enter a project; users can request access with a document link. The operator supplies identities, membership and restores offline. The local service account and dedicated on-disk directories are trusted. An attacker with administrative filesystem access is outside the Alpha boundary. The deployment is one host with no HA claim.

A task, attempt and delivered message live in the original Central ledger. A result is a proposal until the latest revisions, dependencies and rights pass the transaction fence. Explicit disclosure and result reads are delivery boundaries. Copies already delivered cannot be recalled. Human decisions may be refused, postponed or appealed. The service never uses employee activity to rank people. An operational receipt speaks only for its recorded operation. No participant's assertion silently publishes a document or forces an external transaction.

API callers and documents are untrusted. Do not accept identity in business JSON, interpret files as instructions, discover terminal files, follow user paths, or load remote assets. The only effect sink in this build is a local synthetic fixture. No real connectors, telemetry, surveillance or training. The physical enterprise target remains two RTX PRO 4000 Blackwell cards. For local synthetic Codex jobs use [Glimmer](../prytaneia/glimmer.md). Gemma is retired. The [candidate review](../prytaneia/model-selection.md) records the original shortlist. The previous Qwen4-35B-A3B NVFP4 preflight and single-card Qwen3 baseline retain their separate evidence. No result transfers between them.

## Experiment registration (before Alpha implementation)

Use 10 synthetic principals, two projects, fixed seed 7401, 1/2/4/8 concurrent clients. Compare a static client that explicitly re-reads all assigned work after a revision with Central's dependency-driven updates. Supply identical current inputs to both before scoring. Acceptance requires identical final expected answers, zero unauthorized outputs, zero accepted stale revisions, no unrelated reactive reruns and at most one synthetic effect per idempotency key. Report raw samples and nearest-rank p50/p95/p99 with N. No latency improvement threshold. Measure wall time and observed counts; uninstrumented energy/network/model metrics remain unknown. No simulated CPU observation counts as a GPU result.

For the locked single-card fixture preserve native token/page gates and whole-distribution thresholds from verify_engine.py. Both simultaneous requests must be admitted in the first wave with at least one common physical page. Show pinned tokenizer boundaries, admission/revoke, pressure and complete outputs separately. Unavailable hardware or a missing locked runtime is NOT_RUN. Never enable native multi-tenant page reuse without a tested confidentiality boundary. Independent review precedes release.
