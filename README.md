# MintVyuha

Agentic market forecaster and trading assistant for Indian equities (NSE).
Capstone project for the Carnegie Mellon University Agentic AI Program.

**Status: under construction.** Paper trading only: no code path places a real order.

## Idea in one paragraph
Deterministic code builds the daily trading plan, places paper orders and enforces every risk limit.
After the market closes, a team of LLM agents reviews the day and may propose small, bounded changes
to strategy settings. A person approves or rejects each proposal. The LLM proposes; code enforces.

## Layout
| Path | Purpose |
|---|---|
| `src/mintvyuha/` | Application code, in layers: `data` -> `tools` -> `agents` -> `graph` -> `eval` |
| `tests/` | pytest suite |
| `data/registry.yaml` | Variable registry: what may change, by how much, and who approves |
| `data/kb/` | Research-memory records used for retrieval |
| `settings.toml` | Non-secret settings |
| `docker-compose.yml` | Services (database first; worker and web follow) |

## Quick start
```
uv sync                      # install (Python 3.12)
cp .env.example .env         # then fill in the values
docker compose up -d         # start the database
uv run pytest                # run the tests
```
