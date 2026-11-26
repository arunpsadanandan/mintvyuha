# MintVyuha — rules for Claude Code

Work on ONE build-plan step at a time.

## How we work (the owner wants to understand every step)
1. Explain the logic and design of the step in plain words before writing code.
2. Propose the files/functions to change; wait for approval.
3. Write small, readable code with docstrings; no clever one-liners.
4. Show the exact command to run and what output to expect.
5. Add or update a test in `tests/` for each step; `uv run pytest` must pass.
6. Stop after the step's done-check. The owner commits.

## Architecture
- Layers in `src/mintvyuha/`: `data/` -> `engine/` -> `tools/` -> `agents/` -> `graph/` -> `eval/` -> `web/`. A layer may only import from layers before it.
- `strategies/<key>/` holds one plug-in strategy each. A strategy may import shared helpers from `engine/`; no file outside `strategies/<key>/` may name that key. A test enforces this.
- Principle: the LLM proposes, deterministic code enforces. Rules, limits and data checks are code, not prompts.
- All paths and parameters come from `settings.toml` via `mintvyuha.config`. Secrets only in `.env`.
- User-space isolation: every user-owned table carries `user_id` and is protected by PostgreSQL row-level security. Market data and system settings are shared.
- Every agent run writes a JSONL trace to `outputs/traces/` under a run ID.
- Cache LLM responses in `cache/` so reruns are free and repeatable.

## Hard rules
- This repository is self-contained and public: no references to other projects, employers or clients in code, comments, docs or commit messages.
- No employer or client data, ever.
- Broker and personal data stay in `data/private/` (git-ignored). Never print keys or tokens.
- Paper trading only. No code path may place a real order. No LLM on the order path.
- Develop on Windows (PowerShell) with `uv`; deploy on Linux with Docker Compose. Use `uv add` for packages; commit `pyproject.toml` and `uv.lock` together.
- Market data timestamps are stored in IST (exchange time).
