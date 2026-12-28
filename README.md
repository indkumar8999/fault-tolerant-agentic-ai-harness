# Agent harness

A runtime that keeps AI agents running correctly when things fail. Bring an agent and an MCP
server. The harness saves every step, recovers from crashes, and never blindly repeats an action
that might already have happened.

**Status:** stage 1. The runtime, a generic MCP server and the crash tests work. There is no HTTP
API or built-in LLM agent yet.

## How it works

```mermaid
flowchart TD
    CLI[CLI] --> PG[(PostgreSQL<br/>queue, leases, step log)]
    PG <--> Engine
    subgraph Worker [Worker, run many copies]
        Engine[Step engine] --> Agent[Agent interface]
        Engine --> Gateway[Tool gateway]
        Engine --> Hooks[Event hooks]
    end
    Agent --> Any[Any agent or LLM]
    Gateway --> MCP[Any MCP server]
```

For each step, a worker:

1. Asks the agent what to do, and saves the decision.
2. Saves its intent to call the tool.
3. Calls the tool, and saves the outcome.

If a worker dies, its lease expires and another worker continues from the last save. If a call
started but has no saved outcome, the tool's policy decides what happens:

| Policy | When the outcome is unknown |
|---|---|
| `read_only` | Retry |
| `idempotent` | Retry with the same key |
| `checkable` | Ask a status tool, then retry only if the call never landed |
| `unsafe` (default) | Pause for a human |

### What it doesn't promise

It is not "exactly once". No generic runtime can promise that for tools it doesn't control. The
guarantees depend on policies being true: a tool labelled `idempotent` must really be idempotent,
and a `checkable` tool must not land later than its `settle_seconds` allows.

## Try it

You need Python 3.12+ and PostgreSQL 14+.

```bash
python3 -m venv .venv && source .venv/bin/activate && pip install -e '.[dev]'
```
```bash
createdb agent_harness
```
```bash
export HARNESS_DATABASE_URL=postgresql://localhost/agent_harness
```
```bash
agent-harness migrate
```
```bash
agent-harness submit scripted '{"script": [{"tool": "counter_add", "arguments": {"name": "n", "amount": 2}}]}'
```
```bash
agent-harness worker
```

In another terminal with the same setup, `agent-harness show RUN_ID` prints every step and
attempt. If a run is paused, `agent-harness resolve RUN_ID succeeded|failed|retry` continues it.

## Use your own agent and tools

An agent is any object with this method:

```python
async def next_step(self, context: RunContext) -> ToolCall | Finish: ...
```

Add it to `harness.yaml` as `name: module:factory`, point `tool_server` at your MCP server, and
give each tool a policy.

## Tests

```bash
pytest
```

The tests start their own temporary PostgreSQL server and don't touch yours. The suites are
independent, so these can run at the same time in separate terminals:

| Suite | What it covers |
|---|---|
| `test_policy.py`, `test_store.py` | Recovery rules, leases, rejected writes from stale workers |
| `test_engine.py` | Tool, model and database failures in one process |
| `test_crashes.py` | Real workers killed or frozen at each point, for each kind of tool |
| `test_chaos.py` | Several workers under random faults, with fixed seeds |

Effects are counted from the tool server's own log, not from the harness's database.

## Project logs

- [Decision log](docs/DECISIONS.md): what was chosen, why, and what else was considered
- [Build log](docs/BUILD_LOG.md): what was built, what broke, and what's next
