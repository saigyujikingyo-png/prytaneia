# Prytaneia backend acceptance

The current deliverable is the backend only. Authenticate and exercise it through the [HTTP API](api.md). A4 now tests the service with independent clients and a process restart. A6 has no rendering or browser prerequisite. Historical artifacts retain the scope of the source that produced them. They do not qualify a current deployment.

On a historical export of `c6e5f4a`, all **65 unit and integration tests passed**. The original two-desk demo, browser workflow, policy-fenced restore and six selected-model tokenizer pairs ran again from that export. [Clean-checkout results](../../benchmarks/alpha-v1/clean-checkout.json) identify the source, environment and checks. Each row below specifies its own evidence and scope. Independent review is still required before release.

| Gate | Result | Implementation and evidence |
| --- | --- | --- |
| A0. Baseline and source review | PASS | Original 20-test main and 31-test integration. [All twelve #1 findings](review.md), [preregistered experiment](contract.md), source ancestry and separate original data in `benchmarks/` |
| A1. File/policy authority | PASS on local Linux | `office_files`, `office_storage`, `office_schema`. Tests cover simultaneous CAS, explicit review, restore as a new version, duplicate and conflicting nonce, expiry, group changes, migration, file integrity, subprocess stops and fenced backup. [Measured restore](../../benchmarks/alpha-v1/recovery.json) |
| A2. Persistent work | PASS on fixtures | `Office.watch/_refresh/_finish_doc/messages` and the original Central tables. Expected, missing and exact formal versions, topic fanout, draft isolation, stale generator, missed wake-up, closing and corrections. Task-bound private bytes and a slow HTTP download lose access on revoke in `test_alpha_boundaries` |
| A3. Compute control | PASS for tested CPU/process boundaries | `FairQueue`, `ProcessEngine`, `SupervisedResident`. Subprocess stalls, deadline, simulated memory failure, callback isolation, new-request restart, token budget and TTFT boundaries have dedicated tests. 15 data rows passed the [actual locked tokenizer](../../benchmarks/alpha-v1/tokenizer.json). The current private profile disables APC. Hardware findings have their own row |
| A4. Authenticated HTTP API | PASS on Linux loopback with inference off | [Service test](../../qa_backend.py) uses three synthetic principals and two consecutive service processes. Across 31 requests, 26 succeeded, four were denied and one stale update conflicted. The test checks publication, recovery of unread confirmations, supersession and revocation. [Response tests](../../test_prytaneia_backend.py) check JSON errors, absent static routes and authorized attachment handling. Enterprise SSO is NOT_RUN |
| A5. Tools and effects | PASS on local fixtures | `Tools.tool_batch/sync/propose/approve/deliver/reconcile_effect`. Inputs, scope, checks after source changes, decimal budget and object bounds. Destination receipt loss, duplicated send, changed payload, policy expiry and post-acceptance revocation are tested. A real external transaction is outside this authorization |
| A6. Reference workload and recovery | PASS on the registered CPU envelope | [640 client-operation samples](../../benchmarks/alpha-v1/cpu.json), recovery and clean-checkout regression. Per-client delays are distinct from inference token timing. No measured whole-company saving |
| Single-card Qwen3 regression | PASS on the pinned RTX PRO 4000 | [Actual GPU rows, arrays, traces and independent checker](../../benchmarks/alpha-v1/qwen3-gpu/README.md). Six physical pairs, four full-vocabulary comparisons, 15/15 private answers, six paired HTTP cases, 16 timing pairs and the historical prefix/kernel probes passed. The pressured revised request was faster in 8/8 pairs. Whole-scenario time did not improve consistently |
| Candidate metadata | PASS on five public indexes and architecture configs. Static capacity and attention arithmetic only. | [Source pins](../../hardware/office-models.json) |
| Candidate prompt transport | PASS on CPU for 192 synthetic requests per template, five configurations. A private loopback fixture verified a complete response followed by a truncated one without retry. | [Tokenizer results](../prytaneia/model-token-samples.json) and [protocol checks](../../test_prytaneia_candidates.py) |
| Candidate inference, Hestia | MEASURED on synthetic text | [TP2 results](../prytaneia/tp2-results.md) and [reproduction](../prytaneia/tp2-run.md) cover concurrency, evidence extraction, document lookup and the delivery boundary. Private KV sharing, company traffic and production acceptance remain untested. |
| Archived Hestia model (retired) | PASS for two synthetic documents on TP2 | [Gemma 4 31B IT NVFP4](../prytaneia/gemma.md) and [measured receipt](../../benchmarks/gemma-tp2.json). Both approval codes matched. Revocation hid the affected answer and left the other intact. No production or private-cache acceptance. |
| Local Codex default | Synthetic integration only | [Glimmer 1.5 30B NVFP4](../prytaneia/glimmer.md), [local measurements](../prytaneia/glimmer15-lab.md) and [isolated Codex fixture](../../benchmarks/glimmer-codex.json). No automatic switch or production approval. |
| Model handover | PASS on CPU loopback. Hardware switch NOT_RUN | [Ten desks, five API lifetimes](../prytaneia/model-switch.md) and [fixture receipt](../../benchmarks/glimmer-model-switch.json). Eight confirmed successors. A mismatched model listing received no prompt. A worker lost after a complete synthetic stream left one unresolved attempt and no repeated send. |
| Per-request model comparison | PASS on archived synthetic results | [Paired review](../prytaneia/model-regression.md) and [summary](../../benchmarks/model-regression.json). 1,740 requests per model across 13 groups, with 6 no-answer outcomes and 1 unknown across 3 models. An individual main report covers 1,668 requests. New inference, hardware changes and production promotion NOT_RUN. |
| Duplicate ordinary notices | PASS on local synthetic receipts | [Loss, restart, separate approval, concurrent reservation and expiry](../prytaneia/notification-receipts.md). Same local fixture delivery count fell from two to one in both schedules. The separate WeCom SDK experiment used memory frames. Real messages and network service NOT_RUN. |
| Office Git concurrent record drafts | PASS on synthetic local HTTP, Python 3.10.22 and 3.12.3 | [Triples, six paired schedules, process interruption and spreadsheet counterexample](../prytaneia/record-merge.md). Each schedule published 36 reviewed changes. Deferring confirmation and review avoided 30 obsolete reviews. No automatic publication, live queue, enterprise traffic or employee productivity measurement. |
| A7. Historical Qwen4 on Spark | NOT_RUN for inference | One-GB10 smoke launcher, offline reviewed text path and pinned ARM image are supplied. No active Office allocation or model forward on GB10 was observed by the time of this report |
| A7. Historical Qwen4 dual-board plan | NOT_RUN with this image and checkpoint | [Pinned checkpoint and image](../../hardware/qwen4-nvfp4.lock.json). All 35 checkpoint files verified on the local single RTX host. An independent pass reconciled 11 shards and 124,267 tensor entries. The actual native and compatibility tokenizers produced equal token IDs for 6/6 Office inputs. A GB10 allocation covers a different machine class. Do not count model staging, remote board inventory or a synthetic API mock as a forward |
| Production release | NOT_RUN | No production traffic, external writes or company materials. Independent review, identity gateway, key storage, operational recovery and target capacity qualification are outstanding |

## Two-stage work and personal handover

The [workflow and raw timings](../prytaneia/continuity.md) apply only to the synthetic CPU path. An isolated source export of `8b6127f` passed 275 tests, including the [synthetic ERP contract](../prytaneia/erp-contract.md). The earlier run on `202c847` passed 272. The added tests cover withheld evidence, errors without a source revision and response substitution. The handover benchmark and process checks retain their original revision labels. None of these checks contacts an enterprise service or infers deployment readiness.

| Check | Observed scope | Evidence or limit |
| --- | --- | --- |
| Permission to use a derived field | Separate source agreement, independent downstream confirmation, expiry, corrections, withdrawal and change of role | [Derivation tests](../../test_prytaneia_derivation.py). At most two managed stages. No automatic document forwarding |
| Shift handover | Personal stale-view rejection, expiry without writes, role loss during response, optional ranking restricted to ties | [Handover tests](../../test_prytaneia_briefing.py) and [HTTP scenario](../../qa_continuity.py). Three server lifetimes and 61 requests |
| Concurrent wake | Ten people, 64 documents, 32 affected per independent round | [Samples](../prytaneia/continuity-samples.json). 270 relevant responses, 30 unchanged views. Local HTTP only |
| In-place upgrade | v4 writer, injected failure with rollback, v5 reader, old writer refusal and v5 reopen | [Reproduction](operations.md#employee-handover-in-schema-5). Complete synthetic backup and rollback rehearsal remains a separate operational requirement |
| ERP reads | Four typed fixture views, refusal of an old response after revoke and regrant, missing or disputed inventory, no fallback or automatic resend | [Contract tests](../../test_prytaneia_erp.py). Real delegation, event feed, formal effects and production retirement are NOT_RUN |

## Delegated evidence and coordination

These are protocol tests on synthetic inputs with the model disabled. The [paired workflow](../prytaneia/coordination-window.md) counts affected commitments. It does not measure general productivity or the prevalence of poor management.

| Check | Outcome | How to reproduce |
| --- | --- | --- |
| One employee, company, purpose, local login and short delegation | PASS on loopback. Old grants, responses and approvals cannot supply a new scope | [Tests](../../test_prytaneia_delegation.py) cover expiry, changed source, duplicate events, missed events, removal, regrant and restart |
| Shared change with isolated refresh | PASS on loopback. With only the first fresh projection present, three affected approvals are unavailable and the other two projections cannot be read | [Local operator procedure](operations.md#delegated-checks-in-schema-6) and [three-document exercise](../../qa_commitments.py) |
| Directed coordination | PASS on 12 explicit cases. 22 expected conflict labels by case, person and slot, no missing or extra labels. 72 unrelated views unchanged | [Observed and expected labels](../prytaneia/delegation-samples.json). Waiting clients use HTTP long polling. No messages leave the service |
| Approved copies versus live dependencies | 8 paired schedules, 12 attempts between a change and the human check. 12 obsolete packets delivered manually, zero with the guard. Both workflows replaced 24 versions. A new revision with the same date required three extra reviews in a separate control | [Schedule records](../prytaneia/commitments-samples.json). Local packet hashes and attachment bytes checked. A packet valid at submission may still need correction later |
| Recheck only affected uses | PASS on 8 paired sets of changes. Prior approvals still required for all 24 materials per arm. On revision, strict handling required 24 rechecks, scoped handling required 16. Neither arm delivered an obsolete material | [Records](../prytaneia/revalidation-samples.json) and [failure cases](../../test_prytaneia_revalidation.py). Loopback only. The reported unit is one document under one change, irrespective of the number of people involved |
| Settlement | PASS under local failure injection. Loss before sink reservation prevents submission. Receipt loss after invocation retains uncertainty | The delivery tests check the independent local receipt. An invoked operation is never silently retried |
| Previous schema 11 release | PASS from schema 4 through 10 writers using synthetic records. Each case exercises rollback, upgrade, older writer refusal and v11 reopen. A pending review, scheduled return and an explicit v10 contact choice survive. No volunteer or contact consent is inferred. | [Upgrade instructions](operations.md#follow-up-in-schema-11), [review recovery](../../test_prytaneia_reviews.py) and [contact recovery](../../test_prytaneia_contacts.py) |
| Job relationships | PASS on 10 local principals and three service starts. A restricted steward can see one direct use and a separately authorized colleague can see a second. The consumer cannot read either source document. The previous delivery remains visible as a correction until the new local receipt. | [Flow tests](../../test_prytaneia_flow.py) and [observations](../prytaneia/dependency-map-samples.json) |
| Publication impact | PASS on 16 independent factory instances. All 48 visible forecasts agree with the active bases, work cues and fixture deliveries. Of 24 jobs per arm, 24 need recheck under exact-version policy and 12 under predeclared field policy. No obsolete action succeeds. A hidden use is independently invalidated on a material edit. | [Cases](../prytaneia/impact-matrix-samples.json) and [procedure](../../qa_impact_matrix.py) |
| Finding a colleague | PASS on opt-in names scoped to role, document, slot, entity and current permissions. Withdrawal before the first response byte suppresses the body. Unrelated changes retain identical views. Ten concurrent clients made 200 local reads over 20 contact changes. | [Contact tests](../../test_prytaneia_contacts.py), [timings](../prytaneia/dependency-map-load.json) and [limitations](../prytaneia/dependency-map.md) |
| Joint checks | PASS on local fixtures. Two orders individually fit. The aggregate shortage is 2. Ten open reads include three joint recipients. Five personal views remain identical. Exact event aliases count once, hidden orders do not enter the visible sum and unrelated edits keep valid work stable. | [Paired releases](../../test_prytaneia_shared.py) and [ten-person run](../prytaneia/shared-work-samples.json) |
| Named review | PASS on submitted workspace drafts. Concurrent invitations have one winner. Accepting a request does not approve a document. Restart preserves an accepted request. The reviewer cannot read the source private item. | [Assignment tests](../../test_prytaneia_reviews.py) and [CLI recovery](../../qa_shared_work.py) |
| Shift preparation | PASS on the synthetic clock and a real expiry timer. Revocation before the response yields no protected body. Ten expired sessions are refused. The preparation reader commits no employee actions. | [Shift tests](../../test_prytaneia_day.py), [load script](../../bench_shared_work.py) and [local observations](../prytaneia/shared-work.md#复现与证据) |
| Cross-role checks | PASS on two synthetic orders. 320 individual briefing reads, 40 scoped expansions and four distinct conflict episodes. Three begin while unrelated inputs are pending. | [Scope and raw observations](../prytaneia/order-signals.md) |
| CLI stop | PASS for SIGINT and SIGTERM during request startup and after handler completion, failed worker startup, and repeated process exits. | [Subprocess tests](../../test_prytaneia_shutdown.py) |
| Office Git direct approvals | PASS on 32 isolated runs. Before dispatch, 16 of 24 materials need review and all 16 are held. After dispatch, all 16 affected materials require correction. Eight unaffected briefings stay identical at each boundary | [Stored cases](../prytaneia/records-samples.json) and [reproduction](../../qa_records.py) |
| Successive revisions | Ten concurrent readers at five checkpoints. At 100 note-only revisions all eight desks and the reviewer keep their briefings. One packaging change then affects exactly four desks | [Timings and query plans](../prytaneia/record-load-samples.json) and [loopback exercise](../../qa_record_load.py). The 50 requests at revision 100 had a local p95 of 14.97 ms in the revised run. No LAN or production SLA measured |
| Failure handling | PASS for raced publication, missing receipt, incompatible source, expired authority, changes before dispatch, ambiguous output, loss of reply, and fenced backup restoration | [Local tests](../../test_prytaneia_records.py). Explicit opt-in applies to one direct use. Unregistered documents, ordinary manual decisions and forwarding stay strict |
| Deployment | NOT_RUN | Real employee login, ERP event delivery and revocation, formal external effects, live communication, adoption, labor savings, model execution and hardware are outside these results |

## Follow-up and rechecking

| Check | Local result | Evidence |
| --- | --- | --- |
| Live coordination | Ten synthetic identities. Three see a shared shortage. Volunteering and then waiting change the priority for the relevant desks. Seven other views stay identical. The original comparison returns at full priority on a new shortage. | [Three process runs](../../qa_followup.py), [fixed output](../prytaneia/followup-samples.json) |
| Receipt discipline | A lost receipt stays uncertain until authorized reconciliation. A new internal version cannot settle an earlier delivery. Two local fixture packets in the CLI scenario, with the original preserved. No external effect. | [Faults and office records](../../test_prytaneia_followup_edges.py) |
| Identity and concurrency | One successful take in a four-request race. Stale claims, wrong actors, lost routes and invalid slots refused. Private promises recover after restart. A prior backup stays fenced. | [Business states](../../test_prytaneia_followup.py), [recovery checks](../../test_prytaneia_followup_edges.py) |
| Ten simultaneous readers | 200 HTTP reads across 20 waves. Exact priorities, complete membership and unchanged unrelated work checked. No throughput or production target inferred. | [Raw timings](../prytaneia/followup-load.json), [method](../../bench_followup.py) |

The [scope and limits](../prytaneia/followup.md) cover the synthetic cases above. Real inboxes, business data, employee productivity and candidate model inference remain `NOT_RUN`.

## Hestia target host

[Procedure and measurements](../prytaneia/target-host.md) and [sanitized synthetic samples](../prytaneia/host-samples.json) cover a separate Linux run on schema 11. Schema 12 was verified on a separate CPU test machine.

| Check | Observed | Remaining boundary |
| --- | --- | --- |
| [Revocation and malformed responses](../../test_prytaneia_interrupt.py) | PASS with stalled headers, partial bodies, rollback, trickled bytes and unencodable text | Server-side cancellation and memory reclamation require a real provider |
| Transport edge cases | PASS. Revocation before request prevented delivery. After a 17-byte short write the unsent suffix was discarded. A synthetic disk sync failure prevented the entire batch from starting. The 320-connection exercise returned to its initial thread and file descriptor counts | No real model used. A process cannot retract bytes already accepted by the local OS |
| [Parallel office work](../../qa_host_load.py) | PASS with two occupied slots and one paused 250 MiB upload. The next request finished after a revocation. The unrelated stream stayed live until cancelled. Restart preserved the four outcomes | Loopback, fixture replies, one bounded overlap trace |
| [Model protocol](../../qa_model_loopback.py) | Four complete 192-input synthetic runs at requested widths 1, 4, 8 and 10. Injected failure left 1 unknown of 20 attempted and 172 unstarted | No inference, quality or model performance claim |
| [Two GPUs](../../qa_gpu_pair.py) | First-run results retained with unchanged copier and GPU query. 252 full destination comparisons passed across three sizes and both directions, including 12 warmups | Copy API only. Physical route, collectives, model fit and sustained throughput unverified |
| [Upgrade](../../qa_upgrade.py) and [recovery](../../qa_recovery.py) | Each original writer from v4 through v10 upgraded to v11 on the target host. Stale restore rejected | Synthetic stores. No production rollout or service-level objective |

## Backend verification

With inference disabled, the [HTTP workflow tests](../../test_prytaneia_backend.py) check access approval without automatic discovery, private workspace isolation, explicit draft publication and closure of task-scoped tools. The delivery check uses only a temporary local fixture. After simulated acknowledgement loss it reconciles the existing receipt without sending another proposal. The [process check](../../qa_backend.py) uses a separate database and restarts the service before the subscriber's first read.

## Reproduce

Run these from the submitted checkout in a private, newly created runtime directory. The integration tests exercise isolated subprocesses and local loopback. The main service has no third-party Python requirement.

```sh
R=$(mktemp -d)
mkdir -m 700 "$R/tmp"
export TMPDIR="$R/tmp" TMP="$R/tmp" TEMP="$R/tmp" PYTHONDONTWRITEBYTECODE=1
python3 -B -m unittest discover -v
python3 -SB qa_backend.py --out "$R/backend.json"
python3 -SB qa_shared_work.py --out "$R/shared.json"
cmp "$R/shared.json" docs/prytaneia/shared-work-samples.json
python3 -SB qa_dependency_map.py --out "$R/map.json"
cmp "$R/map.json" docs/prytaneia/dependency-map-samples.json
python3 -SB qa_impact_matrix.py --out "$R/matrix.json"
cmp "$R/matrix.json" docs/prytaneia/impact-matrix-samples.json
python3 -SB qa_followup.py --out "$R/followup.json"
cmp "$R/followup.json" docs/prytaneia/followup-samples.json
python3 -SB bench_followup.py --out "$R/followup-load.json"
python3 -SB bench_dependency_map.py --out "$R/map-load.json"
python3 -SB qa_order_signals.py --out "$R/signals.json"
cmp "$R/signals.json" docs/prytaneia/order-signals-samples.json
python3 -ISB qa_model_candidates.py --out "$R/static.json"
python3 -SB qa_model_workload.py export --out "$R/office-prompts.jsonl"
python3 -SB qa_coordination.py --out "$R/cases.json"
python3 -SB qa_continuity.py --out "$R/shift.json"
python3 -SB qa_delegation.py --out "$R/delegation.json"
python3 -SB qa_commitments.py --out "$R/commitments.json"
python3 -SB qa_revalidation.py --out "$R/revalidation.json"
python3 -SB qa_records.py --out "$R/records.json"
cmp "$R/records.json" docs/prytaneia/records-samples.json
python3 -SB qa_record_load.py --out "$R/record-load.json"
cmp "$R/delegation.json" docs/prytaneia/delegation-samples.json
cmp "$R/commitments.json" docs/prytaneia/commitments-samples.json
cmp "$R/revalidation.json" docs/prytaneia/revalidation-samples.json
python3 -SB bench_briefing.py --out "$R/wake.json"
python3 -SB qa_large_files.py --out "$R/large.json"
python3 -SB bench_coordination.py --out "$R/handover.json"
python3 -B bench_alpha.py --out "$R/cpu.json"
python3 -B qa_recovery.py --out "$R/restore.json"
python3 -B demo.py --data "$R/two-desk"
```

The optional historical Qwen3 tokenizer checks use Transformers 4.57.6, tokenizers 0.22.1 and Jinja2 3.1.6, then run `python qa_tokenizer.py --tokenizer "$MODEL" --out "$R/tokenizer.json"`. Raw timings may vary. The expected access results, document values and count of affected tasks should not.

## Interpreting the CPU experiment

Each concurrency level independently replays seed 7401 with 40 tasks, 10 users and two projects. Both arms see exactly the same current formal document before final scoring. A static consumer explicitly refreshes all 40. Central regenerates only ten affected tasks, recording no unrelated rerun. Both arms have 40 correct final answers at each level. The fixture rejected ten deliberately unauthorized reads and observed one local destination effect across two submissions at each level. This is a count of eliminated work in this workload. The model call count is zero for both arms.

The raw rows distinguish queue and service time and include answer hashes. Final reactive response p95 was 4.400, 24.485, 4.771 and 25.649 ms at 1/2/4/8 clients (40 final observations per cell). The test does not establish monotonic scaling, savings per employee, or a latency SLA. Cold-start and queuing regimes differ; full recorded p50/p95/p99 are in the data. GPU kernel energy, real-world network traffic and human review time were not instrumented.

The measured single-object recovery drill used 131,072 bytes. Backup took 3.37 ms and restore through re-open and verification took 30.17 ms in this run. A revoked reader remained denied and the older authority snapshot remained fenced. No general RTO or physical-disaster recovery guarantee follows from one local run.

## Large attachments and calendar coordination

The [full-size exercise](../../qa_large_files.py) uses the normal service process, fresh principals, raw HTTP uploads and independently hashed downloads. [Three Linux runs](../prytaneia/transfer-samples.json) cover 250 MiB drafts, a private item, promotion, approval, a restart and ten simultaneous readers per run. Both upload routes reject one byte above the cap before receiving a body. An authorized second publisher confirms a shipment constraint while receiving a file. Both subscribed readers see the same two event IDs. A third principal has an empty inbox. A later human correction retracts the warnings. The target LAN, identity gateway, inference hardware and real business systems remain NOT_RUN in this exercise.

[Transfer tests](../../test_prytaneia_transfers.py) also exercise a partial upload, damaged object, old authorization, private expiry, interrupted delivery, quota, restore, source revision and migration. [Shipment tests](../../test_prytaneia_shipments.py) check both arrival orders, concurrent confirmations, transaction rollback, invalid dates, explicit withdrawal, deadline, cancellation, budget exhaustion and independent permissions. The [operator guide](operations.md#workspace-dependencies-in-schema-3) covers the ledger change.

## Cross-entity coordination on synthetic records

These checks extend the backend on an isolated development branch. They preserve the historical A0–A7 results above. See [case flows and per-request timing](../prytaneia/coordination.md) and the [route contract](api.md#managed-release-workflow).

| Need | Implementation | Reproduction and outcome |
|---|---|---|
| One explicit authority per use | [Coordination](../../office_coordination.py), [schema 4](../../office_schema.py) | [Coordination tests](../../test_prytaneia_coordination.py) passed on synthetic Linux. They cover role separation, two racing decisions, revoked authority, slot loss, source mismatch, stale revisions and expiry before commit or response. |
| Shared history with private work | [Files](../../office_files.py), [branch and handover projections](../../office_coordination.py) | Only visible active forks enter the current view. A task change invalidates its promoted draft. Credentials and private workspace bytes are absent from the branch list. |
| Reuse across organizations | [Three-profile run](../../qa_coordination.py), [server](../../office_web.py) | Three fresh ledgers, 255 local HTTP responses and 12 clean service exits. Every case rejected stale delivery, then matched one initial local packet and one independent correction. Opening a new case copied zero releases. |
| Crash and recovery | [Tools](../../office_tools.py), [recovery](../../qa_recovery.py) | Real process exits before and after local fixture output. Missing receipts stayed unknown. A matched receipt settled exactly once. An earlier backup could not restore a withdrawn permission. |
| Targeted impact under contention | [Ten-person run](../../bench_coordination.py) | Each batch identified exactly the affected 32 of 64 synthetic cases. No inference was needed. The published measurements are loopback client times only. |
| Production connectors, private files, LAN, hardware or model intervention | None in this exercise | NOT_RUN. No external transactions, customer messages, monitoring, hardware allocation or model training. |

## Operator intake and employee confirmation

| Scope | Reproduction | Observed on synthetic Linux data |
| --- | --- | --- |
| Offline intake | [Intake tests](../../test_prytaneia_intake.py) | Names and pinned source checks, changed files, private visibility, capacity changes, duplicate identities, restart and real subprocess exits before and after commit |
| Employee confirmation | [Draft HTTP tests](../../test_prytaneia_drafts.py) | Session-bound mapping, current grants, exact content check, task scope, conflicting formal heads, rollback, concurrent replay and response interruption |
| Ten desks | [Exercise](../../qa_intake.py) and [results](../prytaneia/intake-samples.json) | 40 arrivals seen in the correct personal briefings. 20 reviewed publications, 10 confirmed exact matches and 10 private notes. One intervening change forced fresh review. All 40 outcomes reconciled after expiry and recovery |
| Capacity boundary | [Large duplicate exercise](../../qa_intake_limits.py) | Two 250 MiB items consumed 500 MiB of workspace and 250 MiB of object storage. One publication, one private copy. Full recovered bytes verified. Both one-byte-over cases rejected |

The tests use explicitly generated files, simulated employee identities and local loopback. Real employee work, physical LAN throughput, enterprise connectors, interactive document editing and authorized disposal of source records remain untested.

## Limits and review checklist

* One host owns the SQLite ledger and the local object store. External administration, backups, TLS and restore approval are trusted boundaries.
* Alpha work items follow one formal document and up to eight approved fact topics. A revision may cancel or coalesce obsolete work. Arbitrary cross-document workflow programming and a managed enterprise directory are not provided.
* Document search and content extraction use bounded local resources. Office does not index private desktops, process executable uploads or inherit arbitrary connector credentials.
* Check error and incomplete output separately. A successful file operation proves no model quality property. A real GPU model result proves no legal grant or approved external operation.
* Before release, independently inspect the permission predicates, migration and restore fence, derived workspace handling, native prompt admission, disclosure cutoffs, subprocess lifecycle, and data/telemetry paths. Never import an unrelated system's research data to complete a gate.

## Resumable intake and inventory preview

[Operator guide and reproduction](../prytaneia/office-pipelines.md) · [Synthetic measurements, failures and source hashes](../prytaneia/pipeline-samples.json) · [Session API](api.md#personal-drive-intake)

| Boundary | Exercised on Linux CPU | Still open |
| --- | --- | --- |
| [Directory and recovery](../../qa_pipeline_recovery.py) | 13 real process exits and resumes. The 250 MiB run committed 63 blocks despite a short read and restart. Hash matched. Tests include expired or superseded grants, stale callbacks, hidden items and damaged originals. | Real provider identity, tenant pagination and permission events, physical power loss and WAN throughput |
| [Originals and review](../../qa_pipeline_documents.py) | 19 synthetic files through native programs. One XLSX candidate and 18 review outcomes. Three OCR readings produced no automatic orders. Damaged model input rejected and real sandbox timeout exercised separately. | Other layouts, document authenticity, malicious input containment under production resource controls and real OCR accuracy |
| [Employee to inventory](../../qa_office_pipelines.py) | Separate CSV and XLSX runs, each with 10 identities, 61 HTTP checks, 27 blocked private reads, one preview and 3 authorized conflict labels. None remained after source removal. No release. | Issuer-approved identity and revision proof, enterprise delivery and production policy |
| Migration | Eight prior writers, schemas 4 through 11, tested on isolated stores upgraded to 12. Rollback after an injected error, reopen, previous writer refused. | Target host upgrade and production restore exercise |

The API runs on loopback with synthetic source and preview replies. Document throughput and OCR accuracy cannot be inferred from these fixtures. The CPU scripts use fixtures without model weights. The model choice and target-host measurements above retain their original scope.

## Transfer of responsibility across workdays

[Runbook](../prytaneia/workweek.md) · [Synthetic records and source hashes](../prytaneia/workweek-samples.json)

| Boundary | Local result | Limits |
| --- | --- | --- |
| [Role change](../../test_prytaneia_staff.py) | Atomic plan and application, session invalidation, no reassignment through legacy setup, stale previews and expiring final grant detected. Nine prior schema writers from 4 to 12 upgraded to 13 after injected rollback. | Operator trusted, no live directory or actual IdP |
| [Read ports](../../test_prytaneia_connectors.py) | TLS loopback, denied identities, redirects, incorrect certificates, ambiguous framing, interrupted or oversized responses, loss of access during reads and missing proof. | Real delegated accounts, revision witness and propagation of revocation NOT_RUN |
| [Five logical days](../../qa_workweek.py) | Ten distinct employees. 448 HTTP checks and 21 TLS requests. 40 overnight preparations. Both prior logins declined on transfer. Six private rechecks denied. Downstream desks wait until new evidence. No release or proposal. | Single synthetic scenario, simulated clock, no claim of continuous load or user productivity |
| [Recovery](../../qa_workweek_recovery.py) | Forced exit in the middle of a handoff, before commit and after commit. Each recovery left one event. 250 MiB file checked over two TLS streams after a 36 MiB break. | No physical power loss or live network performance claim |

## Enterprise identity and employee-triggered reads

Recorded at commit `91674d8`.

[Operating guide and commands](../prytaneia/enterprise-workspace.md) · [Observed data, per-call timings and source hashes](../prytaneia/enterprise-samples.json)

| Scenario | Local result | Limit |
| --- | --- | --- |
| Full backend | 850 tests passed on each of CPython 3.10.22 and 3.12.3. 41 focused tests in the two new modules. Prior five-day output byte-identical on both. | Synthetic Linux only |
| Ten employees | 156 HTTP operations and 156 HTTPS token inspections. 45 foreign reads and 3 duplicate claims denied. 3 narrow exchanges, 1 inventory receipt. Only the steward and two authorized downstream desks got the coordination prompt. | Four HTTPS origins on loopback. No real tenant or business write |
| Revocation | 9 logouts, 1 owner retirement and 12 denied follow-up calls. Revocation during first admission won. Two process stops before and after commit left no receipt and different durable results. Loss of the private owner channel stopped service. | No remote atomicity, hardware loss or cross-host propagation claim |
| Personal attachment | 250 MiB continuous and interrupted at 36 MiB. In each case all 63 blocks and the employee's full binary read matched. Source withdrawal denied the next fetch. Both fixtures required review. | Throughput and memory measurements are separate from logical checks |
| Morning load | Four runs of 100 healthy workday reads, plus a ten-client issuer outage and one live withdrawal in each run. The other nine employees retained access on recovery. | Issuer backlog varied only on the synthetic service. No production capacity rating |

## Cross-process reads and recovery

[Protocol, deployment and reproduction](../prytaneia/service-recovery.md) · [Measurements and source checksums](../prytaneia/service-samples.json)

| Check | Evidence per interpreter | Boundary |
| --- | --- | --- |
| Backend | 877 tests passed on each of CPython 3.12.3 and 3.10.22. 27 tests in the two new modules. Nine previous scenarios kept their business results. | Linux, synthetic data |
| Team | Four HTTPS processes. Ten desks. 14 one-use grants redeemed once each. The conflict reached the three affected employees. Removing the stock scope left the order available and reassigned the next check to its steward. | Same machine and test harness |
| Stock | Four accepted and eight denied previews. Two different confirmed values for a single revision invalidated both uses. Restart did not restore a disputed revision. | Separate fixtures, shared format. No real ERP, reservations or outbound actions |
| Recovery | Hard exits either side of commit kept the position at 3 or advanced it to 19. Fresh synchronization reached 22. The restored copy drained to 1046, stopped offline and resumed to 1048. | Application exit and link outage. Physical power loss untested |
| File | At 36 MiB, withdrawal removed the committed prefix references. A fresh 250 MiB control matched end to end. A separate interrupted download stopped after 16 KiB and a later fetch returned 404. | Controlled pauses. No network timing guarantee |
| Migration | Writers for versions 4–13 each generated a database. Interrupted upgrade rolled back. Upgraded state reopened with the new writer, previous writer declined. | Local synthetic ledgers only |

## Inventory provider interoperability

[Reproduction instructions](../prytaneia/inventory-interop.md) and [synthetic results](../prytaneia/inventory-samples.json). The provider contract adds no new Office schema or default service.

| Check | Observation | Limit |
| --- | --- | --- |
| Existing ERP application in isolation | 13 pairs of responses from synthetic stock. Seven comparable, six requiring review. No revision header on any pair. | INCOMPLETE. An identical response after reservation and release cannot attest a new revision. |
| Three separate boundary checks | Exchange rejected, fixture ticket rejected, stock response missing a revision. Zero Office stock receipts. | No fallbacks, production credentials or live tenant. |
| Local provider reference | 12 claims, 11 observations, six proofs and four advisory results. Revoking the shortage removed three coordination reminders. | Synthetic clients, permissions, issuer, stock service and witness on loopback. |
| Consumption and recovery | One winner per six contenders for each of use and proof. Exiting after either commit left the spent ticket unavailable on restart. | Process failure only. Distributed atomic revocation and power loss remain unverified. |

### Joint inventory review

[Protocol and reproducer](../prytaneia/stock-groups.md) · [Synthetic measurements](../prytaneia/stock-groups-samples.json)

| Check | Observed | Boundary |
| --- | --- | --- |
| Two separately sufficient orders against the same stock | 30 + 20 against 42 kg. Three of ten workdays gained one coordination cue, seven stayed identical. | Both staff approvals, two owner proofs and all target permissions required. |
| One warehouse steward | 16 assignments in one workspace. No aggregate after 15 confirmations, 2 kg short after 16. | Each assignment retains its own handle, source and consent. |
| Before claiming another order | Removing or replacing a sibling file at the same size prevented the first read. A response requiring review prevented a second read and preserved the first result. | Rechecked local records and file identity without reading another employee’s file contents. |
| Interrupt the second Office receipt | One receipt before commit, two after commit. In both cases two verified provider reads, zero replays and no revived group. | Second reply UNKNOWN. Process failure only. |
| Four phases, ten concurrent desks | 400 workday requests per interpreter with 400 identity checks and no added inventory reads. | Single host, synthetic loopback. No production latency claim. |

### Cross-shift inventory commitments

[Use, recovery and reproducer](../prytaneia/stock-handover.md) · [Business results and individual timings](../prytaneia/stock-handover-samples.json)

| Check | Observed | Boundary |
| --- | --- | --- |
| Overnight continuity | Three eligible staff, one volunteer, seven unrelated workdays unchanged. Two service restarts, new logins, eight operator requests matched to eight provider receipts. A later shortage became open again. | Synthetic business clock advanced 13 and 24 hours. No revival of stock rights. |
| Voluntary handover | Two people competing for one offered case had one winner. Repeating the same command returned the original receipt. The original owner remained responsible until the handover committed. | No assignment or automatic message. Individual shortages retain their own priority. |
| Complete recheck | After restocking, one of two approvals left the case unverified. A fresh sufficient set permitted explicit acknowledgment. Revocation, another demand period and stale confirmations prevented it. | No physical inventory verification, reservation, approval or delivery. |
| Process exit | Four abrupt exits around handover and acknowledgment. Old or new state matched the receipt at each cut. All four replies stayed unknown, with zero additional stock reads. | Local processes and SQLite. No cross-service atomicity or power-cut test. |
| Concurrent requests | Seven phases of 100 workday requests each per interpreter, each with one identity check. No added stock requests. | Synthetic loopback only. |
| Regression | 962 tests passed on each of CPython 3.10.22 and 3.12.3. The two overnight reports matched byte for byte, as did the two crash reports. | Same schema and existing formal follow-up contract. Real provider enrollment and employee adoption remain untested. |

### Early delivery review

[Policy and reproducer](../prytaneia/delivery-watch.md) · [Cases and request times](../prytaneia/delivery-watch-samples.json)

| Check | Observed | Boundary |
| --- | --- | --- |
| Earlier coordination | Ten employees, twelve stages with the feature off and on. A new approval also alerted the designated sales recipient. Seven uninvolved workdays stayed unchanged. Two simultaneous causes produced one task. | Only a reminder. No estimate, reservation, outbound message or inference. |
| Disclosure | 18 isolated orders × 16 consent combinations × 10 employees. All 2,880 views matched the expected audience. Of 288 combinations, 23 exposed a signal to one desk. Direct date conflicts kept the original action. | One synthetic routing policy. No claim about field accuracy, traffic analysis or organizational effectiveness. |
| Failure and continuity | Four forced process exits around approval and withdrawal. Replies stayed unknown. The recovered decisions, receipts and views matched the actual commit point with zero retries. Six response shapes stopped if required proof vanished before headers. | Local ledger and synthetic files. No physical power loss or remote revocation experiment. |
| Rollout | A fresh rule installed through the operator CLI. An invalid allowance did not install it. Reading old data preserved ten existing employee views. A previous reader on a copy omitted the new signal. | No mixed-version service. Retain human review during downgrade. |
| Regression | CPython 3.10.22 and 3.12.3 each passed 991 tests. Each ran 700 timed local requests. The business, disclosure and recovery reports matched byte for byte. | Synthetic local accounts and loopback HTTP. No production connector or model test. |
