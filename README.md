# autoresearch-invoices

*Forked from [miolini/autoresearch-macos](https://github.com/miolini/autoresearch-macos), which is itself forked from [karpathy/autoresearch](https://github.com/karpathy/autoresearch). Adapted from LLM pretraining to invoice entity resolution.*

The idea: give an AI agent a real entity resolution problem — matching invoice issuers and recipients to company IDs in a database — and let it experiment autonomously overnight. It modifies the resolution strategy, runs against a labeled validation set, checks if accuracy improved, keeps or discards, and repeats. You wake up in the morning to a log of experiments and (hopefully) a better matching pipeline. The core idea is that you're not touching any of the Python files like you normally would as a researcher. Instead, you are programming the `program.md` Markdown files that provide context to the AI agents and set up your autonomous research org.

## How it works

The repo is deliberately kept small and only really has three files that matter:

- **`prepare.py`** — one-time data export (MSSQL + S3), markdown conversion, train/val/test split, and the fixed evaluation harness. Not modified.
- **`resolve.py`** — the single file the agent edits. Contains signal extraction (LLM or regex), entity resolution (fuzzy matching, identifier lookup), and confidence scoring. **This file is edited and iterated on by the agent**.
- **`program.md`** — instructions for one agent. Point your agent here and let it go. **This file is edited and iterated on by the human**.

The metrics are **silent_error_rate** (must stay below 0.5%), **auto_rate** (higher = less human review needed), and **cost** (lower = cheaper to run). The agent optimizes the pareto frontier of accuracy vs cost.

## Quick start

**Requirements:** Python 3.11+, [uv](https://docs.astral.sh/uv/), MSSQL access, AWS CLI configured, OpenRouter API key.

```bash
# 1. Install uv project manager (if you don't already have it)
curl -LsSf https://astral.sh/uv/install.sh | sh

# 2. Install dependencies
uv sync

# 3. Set up credentials
cp .env.example .env
# Edit .env with your MSSQL, S3, and OpenRouter credentials

# 4. Export data, download files, convert to markdown, split (one-time)
uv run prepare.py

# 5. Manually run a single resolution experiment
uv run resolve.py
```

If the above commands all work ok, your setup is working and you can go into autonomous research mode.

## Running the agent

Simply spin up your Claude/Codex or whatever you want in this repo (and disable all permissions), then you can prompt something like:

```
Hi have a look at program.md and let's kick off a new experiment! let's do the setup first.
```

The `program.md` file is essentially a super lightweight "skill".

## Project structure

```
prepare.py      — data export, conversion, evaluation harness (do not modify)
resolve.py      — signal extraction + entity resolution (agent modifies this)
program.md      — agent instructions
pyproject.toml  — dependencies
.env.example    — credential template
data/           — exported data (gitignored)
```

## Design choices

- **Single file to modify.** The agent only touches `resolve.py`. This keeps the scope manageable and diffs reviewable.
- **Zero-error priority.** Unlike the original autoresearch which optimizes a single metric (val_bpb), this experiment has a hard safety constraint: silent errors must stay below 0.5%. The agent must balance automation rate against precision.
- **Cost as a dimension.** Every LLM API call costs money. The agent discovers the pareto frontier of accuracy vs cost, trying free models first and only escalating to expensive ones when justified.
- **Self-contained.** Data is cached locally after the initial export. Experiments run against local files without hitting MSSQL or S3.

## License

MIT
