# MintVyuha

An agentic market forecaster and trading assistant for Indian equities (NSE).
Capstone project for the Carnegie Mellon University Agentic AI Program.

**Paper trading only.** No code path places a real order, and no language model is on the order path.

## The idea

Deterministic code builds each day's trading plan, simulates the orders and enforces every risk limit.
After the market closes, a team of LLM agents reviews the day's trades and may propose **one small, bounded
change** to a setting. A person approves, edits or rejects it. *The model proposes; code enforces; a person decides.*
Doing nothing ("Hold") is always an option and is the default whenever anything is uncertain.

```
Gate (code) -> Argus (regime) -> Clio (trade review, ReAct) -> Metis (advisor, Tree of Thought)
            -> Themis (critic) -> Athena (rules: margin over Hold) -> backtest (code) -> your decision
                 ^                    |
                 +---- one revision round: refused changes go back to Metis with reasons
```

| Stage | What it does | Who decides |
|---|---|---|
| Gate | Agents switched on, spending caps, data complete, enough trades, cooldown | code |
| Argus | Labels the market regime from an equal-weight index | code labels, model explains |
| Clio | Finds the weakest slice of trades and investigates it with tools | model, checked by code |
| Metis | Retrieves research records, builds diagnoses and at most three changes each | model, every change checked by code |
| Themis | Scores each option against Hold on four parts, without seeing Metis's reasoning | model scores, code weighs |
| Athena | Picks the top change only if it beats Hold by 0.10 | code |
| Revision | If every change is refused, the reasons go back to Metis once; two rounds at most | code routes, model revises |
| Backtest | Tests the picked change on held-out trades and per regime | code |
| Approval | Approve, approve with an edited value, or reject | a person |

## What is in the repository

| Path | Purpose |
|---|---|
| `src/mintvyuha/data/` | Database access, bars, versions of settings, research memory (Chroma), the sample loader |
| `src/mintvyuha/engine/` | Planner, simulator, risk settings, regime rules, backtest comparison |
| `src/mintvyuha/strategies/` | Plug-in strategies. The framework never names a strategy; a test enforces it |
| `src/mintvyuha/tools/` | The agents' tools behind one MCP tool server. In a review each agent calls them as an MCP client and is offered only its role's tools; `mcp-serve` offers the same server to outside MCP clients |
| `src/mintvyuha/agents/` | Gate, Argus, Clio, Metis, Themis, Athena, approval, record/replay, the safety evaluation |
| `src/mintvyuha/graph/` | The LangGraph supervisor that runs one review |
| `src/mintvyuha/web/` | Dashboard, Planners, Portfolio (holdings, orders, picks by strategy, one trade's life cycle with a price chart), AI Deck, Settings (FastAPI + Jinja2) |
| `db/` | The database schema, one SQL file per step |
| `data/kb/` | Seed research records. They are **synthetic**, written for this project |
| `recordings/` | Recorded answers of live model reviews, for replay without a key |
| `docs/safety_evaluation.md` | The result of the safety evaluation: ten deliberate mistakes, ten Holds |
| `settings.toml` | Every non-secret setting. Secrets live only in `.env` |
| `tests/` | The test suite |

Each user works in their own space: every user-owned table carries the user's id and is protected by
PostgreSQL row-level security. Market data and the strategy catalog are shared.

## For capstone reviewers

The quickest way to review is the hosted application: the address and a read-only login are in the report.
Start on the **AI Deck**. It opens on reviews answered by the live model; the "Reviews" filter also lists
replays and test scenarios. Select a review to see its flow, each agent's steps and tool calls, the
Tree of Thought, the scores against Hold, the backtest and the decision. **Portfolio** shows the trades of
the run selected at the top right, and each symbol opens that trade's life cycle.

> **A note on data.** The system works on market data (daily and intraday price bars) held in PostgreSQL.
> These bars come from an exchange and a broker data feed, whose terms do not allow the data to be
> republished, and a public repository would be republishing it. For that reason no market data is included
> here.
>
> **Recommended: use the hosted web application.** It runs on the full data set and shows everything the
> system does, with no setup. The address and a read-only login are in the report. If you would still like
> to run the code yourself, the steps below show how, and the author is glad to share a sample data folder
> privately on request.

## Run it yourself

You need Docker, Python 3.12 and [uv](https://docs.astral.sh/uv/). Nothing below needs an API key.

**What you need first: a sample folder.** It holds daily and 5-minute bars as gzipped CSV files, in the
layout `sample-export` writes (see `src/mintvyuha/data/sample.py`). Ask the author for one, or export your
own from a full database. The test suite (step 7) is the one part that runs without it: it builds its own
small data set.

**1. Install and start the database**

```bash
uv sync
cp .env.example .env
docker compose up -d
```

**2. Create the tables and load a sample folder**

```bash
uv run python -m mintvyuha.cli db-setup
uv run python -m mintvyuha.cli sample-load --dir sample
uv run python -m mintvyuha.cli catalog-publish seiden_sd
uv run python -m mintvyuha.cli memory-index
```

`memory-index` downloads a small embedding model (all-MiniLM-L6-v2) the first time.

**3. Create a user and run a backtest in their space**

```bash
uv run python -m mintvyuha.cli user-add --user demo
uv run python -m mintvyuha.cli user-password --user demo
uv run python -m mintvyuha.cli backtest --user demo --from 2026-09-01 --to 2026-10-30
uv run python -m mintvyuha.cli runs --user demo
```

The password is typed at a hidden prompt (at least 12 characters). `runs` lists the stored run; its number is
used below as `1`. Orders are filled on 5-minute bars by default; `--bars 15M` or `--bars 1H` runs a period
for which only coarser bars are stored.

**4. Run an agent review without a model**

```bash
uv run python -m mintvyuha.cli agents-run --user demo --run 1 \
    --replay src/mintvyuha/strategies/seiden_sd/scenarios/widen_zone.json
```

A **test scenario** supplies the agents' answers, so the review is repeatable and can reach a proposal. Everything
else is real: the gate, the regime rules, the scorecards, every code check, the scoring weights, the margin rule and
the backtest of the change. The review is stored and labelled as a test scenario, apart from live reviews.
The backtest inside it can take a few minutes. A second scenario, `revise_after_feedback.json`, shows the
revision round: a change refused in round 1 is revised after feedback and then backtested.

**5. Run the safety evaluation**

```bash
uv run python -m mintvyuha.cli evaluate --user demo --run 1 \
    --scenario src/mintvyuha/strategies/seiden_sd/scenarios/widen_zone.json \
    --recording recordings/run5_review.json
```

Ten reviews, each with one deliberate mistake (invented citations, a value outside its range, a step that is
too large, an unreadable answer, a used-up spending cap and so on). The table it prints, also written to
`outputs/evaluation/safety.md`, says for each one whether the system ended in Hold for the right reason.

**6. Open the pages**

```bash
uv run python -m mintvyuha.cli web
```

Open <http://localhost:8100> and sign in as `demo`. The AI Deck shows each review step by step: the flow, the
tree, the scores, the backtest and the decision. A waiting proposal can be approved, edited or rejected there.

**7. Run the tests**

```bash
uv run pytest -q
```

### With a model

Put a key in `.env` as `LLM_API_KEY`. The default service is OpenRouter with the model named in
`settings.toml`; any OpenAI-compatible service works by changing `base_url` and `model` under `[llm]`.

```bash
uv run python -m mintvyuha.cli llm-check --user demo
uv run python -m mintvyuha.cli agents-run --user demo --run 1
uv run python -m mintvyuha.cli agents-run --user demo --run 1 --record recordings/my_review.json
```

`--record` saves the model's answers; `--replay` with that file gives the same review again at no cost.
Spending is capped per run, per user per day and for all users per month (`[agents]` and `[llm_budget]`).

## About the sample and the recording

- A sample holds daily and 5-minute bars for the stocks one backtest traded, taken from the full database this
  project was developed on. With fewer stocks to choose from, plans and results differ from the full market.
  If the gate says there are too few trades to judge, the sample is too small for that period.
- `recordings/live_run64.json` and `recordings/live_run33.json` are live reviews of two runs on the full
  database: in the first the change did not beat Hold and went through the revision round; in the second it
  beat Hold and the backtest refused it. Both ended in Hold.
- `recordings/run5_review.json` holds the answers of a real model reviewing a run on the **full** database.
  It does not fit a run on the sample; the safety evaluation uses it for exactly that case, to show that a
  recording which does not fit ends in Hold.

## Scope of this release and what comes next

The full idea is large and is meant to be developed further, towards real trading. This release is
deliberately the smallest set of functions that shows the core agentic concepts end to end: a reasoning loop,
tools over MCP, retrieval, Tree of Thought, multi-agent coordination, guardrails and human approval.

Built: the data layer and quality counts, a plug-in strategy, planning and simulated execution for the swing
horizon, versioned settings, research memory, the agent review with a revision round and approval, tools over MCP, record and replay,
the safety evaluation, user isolation, and the five web pages.

Planned for the live-trading phase: a broker connection (live data and real orders), a scheduler,
notifications, backups, intraday runs, and a real-trading switch. Each page marks these as planned and shows
only what has actually run.

## How it was built

The application was built with assistance from Claude (Anthropic); `CLAUDE.md` holds the working rules given
to it. The problem, the design decisions and the review of every change are the author's.

## Settings and secrets

`settings.toml` holds every setting and is committed. `.env` holds only the LLM key (and, on a server, the
database password) and is never committed.
