# autoresearch-invoices

This is an experiment to have the LLM optimize invoice entity resolution autonomously.

Given an invoice file (converted to markdown), predict the **issuer_id**, **issuer_address_id**, and **recipient_id** (company IDs from the database). The ground truth comes from human-labeled data. This system processes financial documents — silent errors are unacceptable.

## Setup

To set up a new experiment, work with the user to:

1. **Agree on a run tag**: propose a tag based on today's date (e.g. `mar13`). The branch `autoresearch/<tag>` must not already exist — this is a fresh run.
2. **Create the branch**: `git checkout -b autoresearch/<tag>` from current master.
3. **Read the in-scope files**: The repo is small. Read these files for full context:
   - `README.md` — repository context.
   - `prepare.py` — data loading, evaluation harness. Do not modify.
   - `resolve.py` — the file you modify. Signal extraction, entity resolution, confidence scoring.
4. **Verify data exists**: Check that `data/` contains `companies.jsonl`, `split_val.jsonl`, and `markdown/`. If not, tell the human to run `uv run prepare.py`.
5. **Initialize results.tsv**: Create `results.tsv` with just the header row. The baseline will be recorded after the first run.
6. **Confirm and go**: Confirm setup looks good.

Once you get confirmation, kick off the experimentation.

## Experimentation

Each experiment runs `uv run resolve.py`, which processes the val set and prints metrics. There is no fixed time budget — experiments vary from seconds (regex-only) to minutes (LLM calls for ~320 invoices).

**What you CAN do:**
- Modify `resolve.py` — this is the only file you edit. Everything is fair game: extraction prompts, LLM model choice (via OpenRouter), resolution strategy, confidence thresholds, fuzzy matching algorithms, index structures, hybrid approaches.
- Use any model available on OpenRouter. Prefer cheap models. Discover the best accuracy/cost tradeoff.

**What you CANNOT do:**
- Modify `prepare.py`. It is read-only. It contains the fixed evaluation harness.
- Install new packages or add dependencies. You can only use what's already in `pyproject.toml`.
- Modify files in `data/`.
- Look at `split_test.jsonl` — that's held out for final evaluation only.

**The goal**: Maximize `issuer_auto_rate` and `recipient_auto_rate` (less human review) while keeping `issuer_auto_precision` and `recipient_auto_precision` above 99% and `silent_error_rate` below 0.5%. Minimize `total_cost_usd`.

**Cost** is a real constraint. Every OpenRouter API call costs money. A $0.001/invoice solution at 99.5% precision beats a $0.01/invoice solution at 99.8%.

**Simplicity criterion**: All else being equal, simpler is better. A small improvement that adds ugly complexity is not worth it. Conversely, removing something and getting equal or better results is a great outcome — that's a simplification win.

**The first run**: Your very first run should always be to establish the baseline, so you will run the script as is.

## Output format

Once the script finishes it prints a summary like this:

```
---
total_invoices:           321
issuer_accuracy:          85.05
recipient_accuracy:       91.28
both_correct_pct:         80.37
issuer_auto_rate:         72.90
recipient_auto_rate:      88.47
issuer_auto_precision:    99.57
recipient_auto_precision: 99.65
issuer_silent_errors:     1
recipient_silent_errors:  1
silent_error_rate:        0.311
address_accuracy:         68.80
total_cost_usd:           0.0420
avg_cost_per_invoice:     0.000131
total_seconds:            45.3
model:                    google/gemma-3-12b-it:free
confidence_threshold:     80.0
```

You can extract the key metrics from the log file:

```
grep "^issuer_auto_precision:\|^silent_error_rate:\|^issuer_auto_rate:\|^total_cost_usd:" run.log
```

## Logging results

When an experiment is done, log it to `results.tsv` (tab-separated, NOT comma-separated — commas break in descriptions).

The TSV has a header row and 7 columns:

```
commit	silent_error_rate	issuer_auto_precision	issuer_auto_rate	cost_usd	status	description
```

1. git commit hash (short, 7 chars)
2. silent_error_rate (e.g. 0.312) — use 0.000 for crashes
3. issuer_auto_precision (e.g. 99.57) — use 0.00 for crashes
4. issuer_auto_rate (e.g. 72.90) — use 0.00 for crashes
5. cost_usd total (e.g. 0.0420) — use 0.0000 for crashes
6. status: `keep`, `discard`, or `crash`
7. short text description of what this experiment tried

Example:

```
commit	silent_error_rate	issuer_auto_precision	issuer_auto_rate	cost_usd	status	description
a1b2c3d	0.000	0.00	0.00	0.0000	keep	baseline (regex only - no API key)
b2c3d4e	0.312	99.57	72.90	0.0420	keep	gemma-3-12b extraction + fuzzy resolution
c3d4e5f	1.200	98.20	90.00	0.0380	discard	lowered threshold to 60 (too many silent errors)
```

## The experiment loop

The experiment runs on a dedicated branch (e.g. `autoresearch/mar13`).

LOOP FOREVER:

1. Look at the git state: the current branch/commit we're on
2. Modify `resolve.py` with an experimental idea by directly hacking the code.
3. git commit
4. Run the experiment: `uv run resolve.py > run.log 2>&1` (redirect everything — do NOT use tee or let output flood your context)
5. Read out the results: `grep "^issuer_auto_precision:\|^silent_error_rate:\|^issuer_auto_rate:\|^total_cost_usd:" run.log`
6. If the grep output is empty, the run crashed. Run `tail -n 50 run.log` to read the Python stack trace and attempt a fix. If you can't get things to work after more than a few attempts, give up.
7. Record the results in the tsv
8. **Decision logic:**
   - If `silent_error_rate` increased above 0.5% -> DISCARD (revert). Safety is non-negotiable.
   - If `issuer_auto_precision` dropped below 99.0% -> DISCARD (revert).
   - If `issuer_auto_rate` improved AND safety constraints held -> KEEP.
   - If `total_cost_usd` decreased AND accuracy didn't regress -> KEEP.
   - Otherwise -> DISCARD (revert).
9. If kept: advance branch. If discarded: `git reset --hard HEAD~1`.

The idea is that you are a completely autonomous researcher trying things out. If they work, keep. If they don't, discard. And you're advancing the branch so that you can iterate.

**Crashes**: If a run crashes, use your judgment: If it's something dumb and easy to fix (e.g. a typo, a missing import), fix it and re-run. If the idea itself is fundamentally broken, just skip it, log "crash" as the status in the tsv, and move on.

**NEVER STOP**: Once the experiment loop has begun (after the initial setup), do NOT pause to ask the human if you should continue. Do NOT ask "should I keep going?" or "is this a good stopping point?". The human might be asleep, or gone from a computer and expects you to continue working *indefinitely* until you are manually stopped. You are autonomous. If you run out of ideas, think harder — re-read the in-scope files for new angles, study the train split for patterns, try combining previous near-misses, try more radical strategies. The loop runs until the human interrupts you, period.

As an example use case, a user might leave you running overnight. Each experiment takes seconds to minutes depending on whether LLM calls are involved. The user then wakes up to a results.tsv full of experiments and (hopefully) an optimized resolution strategy.
