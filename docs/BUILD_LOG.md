# Build log

Newest first. Each entry says what was built, how it was checked, what broke, and what's next.

## 2026-12-27: Claude agent

**Built**
- Claude agent on Haiku 5.5, with a token limit per run (`claude.py`)
- `agent_state`, tool listing and `NeedsHuman` in the runtime, usable by any agent
- Options for agents in `harness.yaml`

**Checked:** 128 tests pass. The 16 new Claude tests use the real SDK with a simulated API that
rejects an edited conversation. Three deliberate bugs were all caught: dropping thinking blocks,
storing the reply as `jsonb`, and showing the model the idempotency key.

**Found and fixed**
- With no credentials, the SDK raises a plain `TypeError`, which would have been retried and then
  failed the run. It now pauses with a clear message.
- The first `jsonb` test proved nothing, because its keys were already in the order `jsonb` uses.

**Not tested yet:** the real Claude API, because no credentials were set up. That means real cost,
cache hits and how well Haiku chooses tools are all unknown.

**Next**
1. A first live run with a small task, recording its tokens and cost
2. The HTTP API, with approval before risky calls

## 2026-12-27: Stage 1, the runtime

**Built**
- Postgres store with leases, fencing tokens and a step log (`store.py`, `schema.sql`)
- Step engine and recovery policies (`engine.py`, `policy.py`)
- MCP tool gateway that reconnects (`gateway.py`), and a worker with heartbeats (`worker.py`)
- Generic MCP server with at least one tool per recovery policy (`toolbox.py`)
- CLI and YAML config

**Checked:** 111 tests pass (Python 3.13, PostgreSQL 14.19, MCP SDK 2.4.1).
- 45 kill tests: 9 crash points for 5 kinds of tool, using real processes and `SIGKILL`
- 2 freeze tests: a worker stopped with `SIGSTOP`, then woken after losing its run
- 20 random-fault seeds, each with 6 runs and 3 workers
- The CLI flow (migrate, submit, worker, show), run by hand against a temporary database

**Checked the tests too:** six safety mechanisms were broken on purpose, one at a time. The tests
caught five. Removing the lease check before a tool call went unnoticed.

**Found and fixed**
- That lease check ran before connecting to the tool server, which can be slow. It now runs just
  before sending, and has a test that fails without it.
- A worker that froze between saving its intent and sending could land a call later than the
  status check allowed for. Recovery now waits one lease longer in that case.
- MCP SDK 2.x renamed `FastMCP` to `MCPServer`, so older examples don't work.

**Not tested yet:** a real LLM, a remote (HTTP) MCP server, a full Postgres restart, load, and the
overhead added to each step.

**Next**
1. An LLM agent behind the agent interface
2. The HTTP API, with approval before risky calls
3. Tracing, plus measurements of recovery time and overhead
4. Realistic workloads: a data pipeline, then Kubernetes
