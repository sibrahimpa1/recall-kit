# recall-kit

One memory for Claude Code, Claude Desktop, Codex and any other MCP client. Every memory is a Markdown
file with a source and a git history, and a person can see, correct, limit or erase it.

[![CI](https://github.com/sibrahimpa1/recall-kit/actions/workflows/ci.yml/badge.svg)](https://github.com/sibrahimpa1/recall-kit/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue) ![License: MIT](https://img.shields.io/badge/license-MIT-green)

**[Open the live demo](https://sibrahimpa1.github.io/recall-kit/)**. It runs in your browser with made-up data. Nothing you type leaves it.

![Memory: a map of every memory by project, and one memory with its source, versions and readers beside it](docs/img/memory.png)

All names, companies and dates in this repo and its demo are made up.

## Try it

```bash
git clone https://github.com/sibrahimpa1/recall-kit && cd recall-kit
uv sync --extra semantic      # local embedding model, about 90 MB on first use, no API key
uv run rk --home /tmp/recall-demo demo
uv run rk --home /tmp/recall-demo ui --open
```

Plain `uv sync` works too, with keyword-level recall and no download.

## What it does

**Tells the agents that got it wrong.** An agent that read "net-30" goes on using it after you correct it to
net-45. So the store remembers which client was given which memory, and that client's next recall says what
changed: the old text beside the new one, or that a memory was withdrawn. You see who still has the old
version, and who was told and when.

![Agents: one client, with the correction it will hear about with its next question](docs/img/notices.png)

**Settles contradictions.** Memories that disagree are joined into one question. Keep one, write a new one,
or say both are true. Every decision can be undone until something newer builds on it.

![Review: contradictions with the differing word marked, and the decision next to them](docs/img/review.png)

**Forgets, and proves it.** You first see every version, everything else that mentions it, and which backups
still hold it. Afterwards each layer is searched again: files, index, vectors, raw index bytes, git history
and git objects. The receipt is signed and can be checked again later. The same text cannot come back through
an agent, an import or a restored backup, and `rk backup scrub` cleans old backup files.

![A deletion receipt with the result for each layer](docs/img/receipt.png)

**Shows each agent only its part.** Limit a client by project, type or tag, and mask e-mail addresses, phone
numbers, amounts, links or chosen words. Something outside the view behaves as if it did not exist.

![Agents: what codex may see, with a live preview](docs/img/agents.png)

**Explains recall.** For any question: what was returned, what was left out, and why. Save questions with
their right answers, try other settings against them, and save only what helps.

![Recall: evidence for each answer, settings and saved checks](docs/img/recall.png)

**Travels in time.** Drag the line under the map, or use `--as-of`, to get the memory as it was on that day.
Forgotten items are gone from the past as well. [Screenshot](docs/img/time-travel.png)

**Carries projects over.** Status, blockers, next steps, follow-ups and decisions, ready for the next session
in any client. `rk ics` exports the follow-ups to a calendar.

## Connect a client

Configs to paste are in [`clients/`](clients/): Claude Code, Claude Desktop, Codex, and remote over HTTPS with
a token. [`integrations/`](integrations/) has a skill for Claude Code, a permissions file that asks before a
memory is changed or deleted, and an `AGENTS.md` for other agents.

## MCP tools

| Tool | Scope | Purpose |
|---|---|---|
| `memory_remember` | write | save a fact / preference / decision / project memory (source required; optional `key` for single-valued facts) |
| `memory_recall` | read | hybrid search; every result has `citation`, `source.origin`, `source.file`, `source.commit`. `as_of` answers from a past date |
| `memory_correct` | write | supersede a stale memory |
| `memory_resolve` | write | settle memories that disagree: keep one, merge, or mark both as true |
| `memory_undo` | write | take back a remember, correct or resolve (own operations; `admin` for anyone's) |
| `memory_forget` | forget | without `confirm`: the deletion plan. With it: hard delete, checked layer by layer, with a receipt |
| `memory_updates` | read | what changed among the memories this client was given. Recall and `project_resume` deliver it by themselves, once; `again` repeats it |
| `memory_history`, `memory_conflicts`, `memory_stats` | read | versions with commits, disagreeing pairs, store info |
| `project_update`, `project_add`, `project_close`, `project_decide` | write | status, blockers, next steps, follow-ups (due dates), decisions with rationale |
| `project_resume`, `project_list`, `daily_brief` | read | the briefing a fresh session needs |

## Command line

```text
rk remember TEXT --source S [--type T] [--project P] [--key K] [--tag T]
rk recall QUERY [--as-of DATE] [--project P]      rk explain QUERY [--client NAME]
rk correct ID TEXT --source S                     rk history ID
rk conflicts                                      rk resolve ID ID --keep ID | --merge TEXT --source S | --both
rk log                                            rk undo OPERATION
rk forget ID [--yes]                              rk receipts [RECEIPT]
rk notices [CLIENT]
rk access list|set|remove|preview                 rk check add|remove|run|tune
rk project update|add|close|decide|list           rk resume SLUG     rk brief     rk ics
rk backup create|verify|restore|scrub|prune       rk doctor     rk reindex     rk stats
rk import PATH --origin S [--dry-run]             rk token new --name N --scopes read,write
rk serve [--http]                                 rk ui [--open] [--read-only]
```

![Terminal: remember, recall, correct and forget, each in a new process](docs/img/lifecycle.svg)

## How it is built

```mermaid
flowchart LR
    subgraph Clients
        CC[Claude Code]
        CD[Claude Desktop]
        CX[Codex]
        VA[VPS agent / any MCP client]
    end
    CC & CD & CX -- stdio --> S1[rk serve]
    VA -- "HTTPS + Bearer token (scoped)" --> CA[Caddy TLS] --> S2[rk serve --http]
    S1 & S2 --> API[MemoryStore + ProjectBoard]
    API -->|write| MD[(memories/*.md\nprojects/*.md)]
    API -->|commit| GIT[(.git history)]
    API -->|index| IDX[(index.sqlite\nFTS5 + vectors + conflicts)]
    API -->|append| AUD[(audit.jsonl\nids only)]
    UI[rk ui, this machine only] --> API
    IDX -. rank .-> API
    MD -. "serve + verify each hit" .-> API
    BK[rk backup] -->|AES-256-GCM| OFF[(encrypted .rkb\noff-site)]
    MD & GIT --> BK
```

Three rules hold everything together:

1. **Files are the truth, the index only ranks.** Recall re-reads every hit from its markdown file,
   so a stale, rolled-back or tampered index cannot serve deleted, superseded or altered text. It
   heals itself instead.
2. **Nothing is overwritten.** `correct` creates a new version that `supersedes` the old one. The old
   version stays in history but is never returned as current.
3. **Deletion is physical.** `forget` removes the file, rewrites git history, deletes the FTS rows and
   vectors, then runs FTS `optimize` + `VACUUM` with `secure_delete`. The audit log records *that*
   something was deleted, never *what*.

## Recall quality

[`evals/retrieval_bench.py`](evals/retrieval_bench.py) stores fictional memories and asks questions that share
words with them, questions reworded to share almost none, and questions the store cannot answer.

| Mode | Keyword hit@1 (n=20) | Paraphrase hit@1 (n=24) | Paraphrase hit@3 | Unanswerable → empty (n=10) |
|---|---|---|---|---|
| keyword only (raw BM25 baseline) | 95% | 25% | 38% | 80% |
| hybrid, hashing embedder (zero-dependency fallback) | 95% | 4% | 4% | 90% |
| **hybrid, local semantic model (MiniLM, no API key)** | **100%** | **67%** | **79%** | **100%** |

The thresholds were tuned on that set. This second, small set was never used for tuning:

| Mode (holdout) | Keyword hit@1 (n=4) | Paraphrase hit@1 (n=8) | Paraphrase hit@3 | Unanswerable → empty (n=4) |
|---|---|---|---|---|
| keyword only (raw BM25 baseline) | 100% | 50% | 75% | 75% |
| hybrid, hashing embedder | 100% | 25% | 25% | 50% |
| **hybrid, local semantic model** | **100%** | **75%** | **88%** | **75%** |

[`evals/llm_eval.py`](evals/llm_eval.py) runs the same scenarios with a real model and your own API key. It has
not been run for this repo, and CI skips it without a key.

## Security

- The workspace listens on 127.0.0.1 only. Changes need a token from the page itself and the right origin.
  Use `--read-only` where other people have a login on the machine, and an SSH tunnel to reach a server.
- Remote clients each have a token with scopes (`read`, `write`, `forget`, `admin`), stored as a hash.
- Text that looks like an instruction to the agent, or like a secret, is held back until a person approves it.
- A write that is interrupted is finished or rolled back on the next start.
- Backups are encrypted with AES-256-GCM. A restore is verified in full before it replaces anything.
- The log of who read what holds ids and times, never text. It stays on this computer, outside git and backups.
- Over stdio a client runs as you and could read the files directly, so its view is a filter, not a wall.

[Handover and runbooks](docs/handover.md) · [Compared with built-in memory, and its limits](docs/tool-comparison.md)

## Develop

```bash
uv sync --all-extras
uv run ruff check src tests demo && uv run mypy && uv run pytest   # the demo tests need Node
uv run python demo/build.py                                        # the live demo, in demo/dist
```

The demo is the same page with a browser version of the store in [`demo/`](demo/). Its data comes from
`rk demo`, and [`tests/test_demo.py`](tests/test_demo.py) compares its answers with the server's. It searches
with the hashing embedder, not the semantic model. It has no files, git history or backups, so its deletion
receipts cover only the browser's copy and are not signed. No agent is connected to it either, so it shows
who will be told, and the sample shows who was.

Built by [Senka Ibrahimpašić](https://github.com/sibrahimpa1). [MIT License](LICENSE).
