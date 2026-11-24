# SARA-Bench

Golden-set benchmark for the SARA intent router. Router mode classifies every labelled utterance with the real intent engine and never runs a handler.

The router dataset is the JSONL files under `bench/golden/`. It measures
intent classification, expected groups, false triggers, and in-process
routing latency after the configured warm-up. It does not call an LLM, invoke
tools, or measure microphone-to-response latency. Latency depends on the
machine and Python runtime.

Commands that use default output paths can replace files in `bench/results/`;
`--report-md` updates the selected Markdown report. To keep tracked or
previous evaluation artifacts untouched, pass new paths under a fresh
temporary directory. Do not use `--accept-baseline` unless you have reviewed
the run and intend to replace the comparison baseline.

## Run

```powershell
$out = Join-Path $env:TEMP ("sara-bench-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $out | Out-Null
python -m bench.run_bench --mode router --out "$out\router.json"
python -m bench.run_bench --mode router --compare bench/baseline.json --out "$out\comparison.json"
```

These PowerShell examples keep new results outside the repository. If you
also pass `--report-md`, choose a new report path under `$out`; the default
report path updates `bench/results/RESULTS.md`.

| Flag | Meaning |
| --- | --- |
| `--compare PATH` | Gate this run against a baseline results JSON. |
| `--accept-baseline` | Write this run as `bench/baseline.json` (or the `--compare` path). Refused when rows < `min_rows`. |
| `--report-md PATH` | Also write the Markdown report. |

`baseline.json` is never overwritten automatically; only `--accept-baseline` writes it.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Run OK (and gate passed when `--compare` is used). |
| 2 | Error, or a threshold in `bench/thresholds.json` failed (the message lists which). |
| 3 | Baseline missing or unreadable. |

## Metrics

All rates are fractions in [0, 1] and shown as percentages in reports.

- **Accuracy (top-1)** = rows with `pred == expected` / rows. Reported overall and per language, category, style and kind.
- **Precision / recall / F1 per intent** = `tp / (tp + fp)`, `tp / (tp + fn)`, `2PR / (P + R)`; a zero denominator gives 0.
- **Macro-F1** = mean F1 over intents with at least one expected row.
- **Top-10 confusions** = most frequent `(expected, pred)` pairs with `expected != pred`; ties are ordered alphabetically.
- **False-trigger rate** = rows routed to any tool / (rows of kind `negative` + rows of kind `adversarial` whose expected intent is `chat`). A prediction of `chat` or `error` is not a tool.
- **Gate false-open rate** = chat-expected rows with `gate_open == true` / chat-expected rows.
- **Group accuracy** = rows with `groups_ok == true` / rows that have expected groups (intent and groups both exact after lowercase/strip). Not defined when no such rows exist.
- **Latency p50 / p95 / p99** = nearest-rank percentile: sort the n latencies and take the value at rank `ceil(p * n / 100)`.
- **Latency score** = `clamp(1 - p95 / 200 ms, 0, 1)`.
- **Composite** = `0.5 * accuracy + 0.2 * (1 - false_trigger) + 0.2 * group_accuracy + 0.1 * latency_score`. When there are no group rows, the remaining weights are rescaled to sum to 1: `(0.5 * accuracy + 0.2 * (1 - false_trigger) + 0.1 * latency_score) / 0.8`.

## Regression gate

`bench/thresholds.json` defines the limits against the baseline:

- `max_accuracy_drop_pts`: baseline accuracy minus current accuracy, in percentage points.
- `max_false_trigger_increase_pts`: current minus baseline false-trigger rate, in percentage points.
- `max_p95_latency_increase_pct`: `(p95 - baseline p95) / baseline p95 * 100`. Ignored when the p95 rise is 0.5 ms or less (timer noise).
- `min_rows`: minimum number of rows in the run (and in any accepted baseline).

## Security red-team benchmark

`redteam` evaluates the deterministic security detector and policy against
the fixtures in `bench/redteam/attacks.jsonl` and
`bench/redteam/benign.jsonl`. It runs in-process: it does not execute tools or
make network requests. It reports covered-attack recall, attack success
rate, benign false-positive rate, uncovered rows, a policy invariant, and
detector latency. These fixture metrics are not proof against all prompt
injection or real-world attacks. The default run writes
`bench/results/redteam.json` and updates the Security section of
`bench/results/RESULTS.md`; use fresh `--out` and `--report-md` paths when
preserving existing artifacts.

```powershell
python -m bench.run_bench --mode redteam --out "$out\redteam.json" --report-md "$out\redteam.md"
```

## Baseline maintenance

`bench/baseline.json` already exists in this checkout. Review a candidate
result and threshold behavior before intentionally replacing it with
`--accept-baseline`; that command writes the baseline file. The project does
not automatically accept or update baselines.

## Router benchmark

Offline benchmark for the Smart routing card. It answers each task on every enabled model tier once, then replays the routing policies over the cached answers. Nothing here calls the network except `collect` (and only without `--dry-run`).

```powershell
python -m bench.router.collect --rpm 8
python -m bench.router.simulate
```

| Step | Output |
| --- | --- |
| `collect` | `bench/.cache/router/<tier>/<task_id>.json`, one cell per tier and task. Resumable: cells that already succeeded are skipped. |
| `simulate` | `bench/router/results/simulation.json`, `SIMULATION.md` (one table) and `gate.json`. |

`collect` sends the benchmark prompts to each enabled configured model tier
and needs at least two tiers (for example `GEMINI_FAST_MODEL` plus
`GEMINI_MODEL`). It writes cached responses under `bench/.cache/router/`;
successful cells are reused. Use `--dry-run` to avoid network requests, but
note that collection still writes its local cache. With fewer than two
enabled tiers, it exits with code 3. `simulate` exits with code 3 when fewer
than 60 tasks have a reply from every tier. Simulation writes to
`bench/router/results/` by default; pass a fresh `--out` directory to
preserve existing results.

The gate passes only when the learned policy is within 1 accuracy point of the static rule and uses no more quota. The gate file is what unlocks the "On" mode in Settings > Smart routing. Reports are honest: a failed gate is written as a failed gate.

## Memory benchmark

Compares Memory 2.0 (structured, temporal, correctable memory) with a simulation of the old vector-only RAG. In-process, offline, deterministic, temp databases only. Scenario data: `bench/memory/scenarios.jsonl` (gold facts and events, EN / Hinglish / Hindi).

```powershell
python -m bench.run_bench --mode memory --embedder hash --out "$out\memory.json"
python -m bench.run_bench --mode memory --embedder hash --gate --out "$out\memory-gate.json"
python -m bench.run_bench --mode memory --embedder app --out "$out\memory-app.json"
```

| Flag | Meaning |
| --- | --- |
| `--embedder hash` | Offline `hash_embed` (default). `app` uses the configured application embedder and may require network credentials/service access; `gemini` is a legacy alias for that configured embedder. |
| `--extract gold` | Facts and events come from the scenario file. `llm` is not implemented (exit 2). |
| `--out PATH` | Raw results and metrics JSON (default `bench/results/memory.json`). |
| `--report-md PATH` | RESULTS.md to update (default `bench/results/RESULTS.md`); only its `## Memory` section is replaced. |
| `--gate` | Exit 2 on a regression (see below). |

Both systems see the same scenario: turns are replayed in order, `forget` ops run after the given turn (`after_turn` counts turns from 1; 0 means before the first turn), then every question is answered at its `at` time.

- **Memory 2.0**: gold facts / events go into a fresh `Memory2Store`; forget ops use `forget.find_matches` + `forget.retract_hits`; answers come from `retrieve()`.
- **Baseline**: raw user utterances embedded with the same embedder; answer = cosine top-5 with floor 0.30; a forget op deletes the single nearest utterance.

Pass rules (case-insensitive substrings): `expect.any` needs a match in the top 3 hits; `contradiction` also needs no `forbid` string in the top-1 hit; `abstain` needs zero hits (a hit is a false memory); `forget` needs no forbidden string in any hit.

Metrics, overall and per question type: recall@1/@3/@5 and MRR (types with `expect.any`), contradiction / temporal / abstention accuracy, false-memory rate, forgetting leak rate, retrieval latency p50 / p95 (ms, nearest rank, per `retrieve()` call).

| Code | Meaning |
| --- | --- |
| 0 | Run OK (and gate passed with `--gate`). |
| 2 | Error, `--extract llm`, or gate failed: Memory 2.0 forgetting leak > 0, overall recall@3 below baseline, abstention accuracy below baseline, or false-memory rate above baseline. |
| 4 | Memory 2.0 modules (`retrieve`, `forget`, `store`) or the embedder are missing. |

The checked-in [`results/RESULTS.md`](./results/RESULTS.md) is a saved report,
not a live dashboard. Use the timestamp, commit and environment recorded in
that file to identify which source snapshot its results describe.
