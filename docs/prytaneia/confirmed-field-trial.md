# Observing the cost of an exact confirmation

This is a new offline CPU exercise for an unmerged branch. The comparison starts at `ec338ef0f942834c8dba92b336f6f74828642437`, after adding version-bound fields. The historic Alpha measurements and controls remain unchanged.

## Question and decision

Does publishing a delivery date revisit unrelated tasks on the same formal file? Only narrow reconciliation if unnecessary dependency evaluations are observed. Retain the change only with identical meaningful outcomes, acknowledgments, authorized versions, correction chains, revocations, budget use and task revisions. An unrelated write should cause zero inline task evaluations, and a matching write should evaluate only the eight matching tasks. Count distinct tasks and total evaluator calls separately. There is no absolute latency gate or model performance claim.

## Protocol declared before comparison

- Use a fresh temporary ledger and fresh IDs in each process. Ten synthetic principals, two projects, one current formal document. An authorized publisher, eight readers and one out-of-project person. Eight readers each follow the same sixteen topics to reach the limit of 128 active project tasks. One topic is delivery. Set a 32-attempt limit. Run with inference disabled.
- Each of 16 rounds publishes a fresh delivery value, an unrelated official field and an informal document-wide fact with the delivery topic. Every fourth round withdraws the delivery value. Resolve the 16 confirmations and 4 withdrawals for all eight people. No other task may advance. A final group removal and a formal head change independently check that policy and full-document invalidation still operate.
- First use a diagnostic process to identify repeated work. If a candidate is warranted, run four pairs of fresh processes, with order AB, BA, BA, AB. A is the local starting revision. B is the candidate. Only use process-local synthetic identifiers. Do not load any earlier business records. Report nearest-rank p50 and p95, N and actual control counts. Preserve raw samples and separate the diagnostic pass.
- The wall clock starts immediately before entering the service command and ends on its return after commit. Count evaluator visits from the invoking thread inside this interval. Background expiry sweeps are outside the counts and can still contribute lock wait. The hook records only task numbers. Keep it identical across arms. The metric excludes human reaction, HTTP rendering, model service and external delivery.
- Compare per-action normalized semantic digests after independent projection checks. Remove variable IDs only by mapping the actual formal version and event to the corresponding inputs. Reject discrepancies instead of averaging across failed runs. No inference about production scale, employee productivity, hardware or network conditions.

## Observed results

All 40 fresh processes had distinct documents, identical normalized outcomes, 160 timed messages, 128 published attempts and no inference per process. The measured B revision is the commit adding this exercise. Only `office_authority.py` and `office_fields.py` changed in the measured modules. [Process samples and source hashes](field-samples.json) include the execution order, unrounded elapsed nanoseconds and the constant visit profile of each operation per arm. Python 3.12.3, SQLite 3.45.1, single local writer, one worker.

| Operation | A distinct / calls | B distinct / calls | N per arm | A p50 / p95 ms | B p50 / p95 ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| Confirm | 128 / 144 | 8 / 24 | 64 | 4.174 / 5.891 | 2.481 / 3.272 |
| Unwatched field | 128 / 128 | 0 / 0 | 64 | 2.987 / 4.221 | 0.899 / 1.154 |
| Same-topic informal fact | 128 / 128 | 0 / 0 | 64 | 2.963 / 4.272 | 0.920 / 1.179 |
| Withdraw | 128 / 128 | 8 / 8 | 16 | 3.123 / 3.611 | 1.487 / 8.249 |

The withdrawal p95 increased in the first trial. With 16 samples the p95 is the maximum. A separate follow-up specified another four complete blocks of the same four pairs before collecting more data. Both trials are retained. In the follow-up, withdrawal p95 was lower on B. Tail behavior under contention remains open.

| Operation | N per arm in follow-up | A p50 / p95 / maximum ms | B p50 / p95 / maximum ms |
| --- | ---: | ---: | ---: |
| Confirm | 256 | 4.076 / 5.793 / 43.285 | 2.183 / 3.048 / 16.865 |
| Unwatched field | 256 | 2.944 / 3.761 / 10.397 | 0.869 / 1.064 / 16.180 |
| Same-topic informal fact | 256 | 2.945 / 3.960 / 26.182 | 0.869 / 1.079 / 1.217 |
| Withdraw | 64 | 3.122 / 3.412 / 4.117 | 1.315 / 1.592 / 1.756 |

The engineering decision rests on dependency isolation and equal results. A matching confirmation still validates each target three times across refresh, claim and publication. The service keeps broad checks on document replacement and policy changes. The expiry sweep can also visit all active tasks. These figures exclude it from the visit count. They do not establish asymptotic SQL cost or a production latency guarantee.

## Reproduce one block

Run from this repository with a fresh local test directory outside the checkout. Each invocation creates an empty ledger, completes the controls and closes it. Use the measured source commits for the historical comparison. Later revisions get a new result set.

```sh
set -eu
A=ec338ef0f942834c8dba92b336f6f74828642437
B=$(git log --format=%H --diff-filter=A -- bench_confirmations.py | tail -1)
test -n "$B"
d=$(mktemp -d)
export TMPDIR="$d" TEMP="$d" TMP="$d"
mkdir "$d/A" "$d/B" "$d/block"
git archive "$A" | tar xf - -C "$d/A"
git archive "$B" | tar xf - -C "$d/B"
cp "$d/B/bench_confirmations.py" "$d/A/"
for key in A1 B1 B2 A2 B3 A3 A4 B4
do
    arm=${key%?}
    python3 -SB "$d/$arm/bench_confirmations.py" --out "$d/block/$key.json"
done
python3 -SB "$d/B/bench_confirmations.py" --analyze "$d/block" --out "$d/result.json"
```

To recheck the included percentile calculations without executing any service command, group the runs by `trial` and the first character of `run`. Zip each `ns` array with the shared `run_order` operation array. For each operation, sort all included durations and take the one-based item at `ceil(n * p)` for each percentile p.
