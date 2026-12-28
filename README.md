# Agent harness

A runtime that keeps AI agents running correctly when things fail. Bring an agent and an MCP
server. The harness saves every step, recovers from crashes, and never blindly repeats an action
that might already have happened.

**Status:** everything below works. The Gemini agent has completed live runs. The Claude agent has only
been tested against a simulated API.

## Highlights

- **Survives crashes.** If a worker dies, another continues from the last saved step.
- **No blind retries.** Each tool has a recovery policy, so an action isn't repeated just because
  its answer was lost.
- **Asks before risky calls.** A person approves or rejects the exact call.
- **Holds conversations.** Follow-up messages get the same crash protection as single tasks.
- **Keeps long histories affordable.** Older steps are shortened for the model, and never deleted.
- **Works with your agent and tools.** Any agent with one method, and any MCP server.
- **Easy to run.** Workers and one PostgreSQL database, with a CLI, an HTTP API and a chat page.

### A crash that doesn't count twice

The worker was killed after adding 42 signups but before saving the answer. Another worker tried
again with the same key, so the total is 42 and not 84.

![A tool call with two attempts, "Outcome unclear, then Done", and a total of 42](docs/images/crash-recovery.png)

### It asks when it can't know

This worker was killed while sending a message. Sending can't be safely repeated or checked, so the
harness stops and asks instead of guessing.

![The page asks "Did send_message work?" and offers It worked, It didn't work and Try again](docs/images/unclear-outcome.png)

### Approval before risky calls

The agent can read freely, but this call waits until a person has seen exactly what will be sent.

![A send_message call waiting, with its text and Approve and Reject buttons](docs/images/approval.png)

### Long conversations, shortened for the model

When the history gets long, the model gets a summary. You can see what it was told, and the full
history stays in the database.

![A conversation in dark mode, showing the summary that replaced older history](docs/images/compaction.png)

*In these pictures a script stands in for the model, so they cost nothing to make, and history is
shortened much earlier than usual. The harness, the database, the tool server and the killed worker
are real.*

## How it works

```mermaid
flowchart TD
    API[HTTP API and CLI] --> PG[(PostgreSQL<br/>queue, leases, step log, approvals)]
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

Run these from a copy of this repository:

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

## Run it with Gemini, free

The `gemini` agent uses `gemini-3.1-flash-lite`, the cheapest Gemini text model open to new users.
Requests are free while the key's project is on the free tier. **If you turn on billing for that
project, the same key starts costing money.** Google may use free-tier prompts to improve its
products, so don't send private data.

Set `GEMINI_API_KEY` in the worker's terminal, start the worker, then submit a task:

```bash
agent-harness submit gemini '"Add 5 to the counter named visits, then tell me its total."'
```

Each step is one request. In December 2026 the free limit for this model was 15 requests a minute.
See yours, including the daily limit, in [AI Studio](https://aistudio.google.com/rate-limit). When a limit is reached, the run waits and
continues by itself.

The same agent works with other OpenAI-style chat APIs: change `base_url`, `model` and
`api_key_env` in `harness.yaml`.

## Run it with Claude

The `claude` agent uses Claude Haiku 5.5, the cheapest Claude model. As of December 2026 it costs
$0.10 per million input tokens and $0.50 per million output tokens, or five times that for prompts
over 100,000 tokens. Calls are billed to your Claude Console account.

Set `ANTHROPIC_API_KEY` in the worker's terminal, start the worker, then submit a task:

```bash
agent-harness submit claude '"Add 5 to the counter named visits, then tell me its total."'
```

`harness.yaml` sets the model, the effort and `max_run_tokens`. A run that reaches that limit
pauses before its next model call, so the last call can go a little over.

A run also pauses, keeping its progress, if the key is missing or rejected. Fix the key, restart
the worker, and use `agent-harness resolve RUN_ID retry`.

## Have a conversation

A run is one task. A conversation is a series of messages where each reply knows what came before.
With a worker running:

```bash
agent-harness chat gemini
```

Leave with Ctrl-D, and continue later with `agent-harness chat --conversation ID`.

Each message becomes a run, so crashes, retries, approvals and compaction work the same way.
Messages are answered one at a time, in order. Typing "yes" in the chat never approves a call:
approval is always a separate answer about one exact call.

See [the design](docs/CONVERSATIONS.md) for details.

### In the browser

With a worker running, start the page and open <http://127.0.0.1:8000>:

```bash
agent-harness api --no-token
```

`--no-token` is for your own machine: it won't listen on any other address, and it refuses requests
from other websites. Any program on the machine can use it, though, including tools your agents run,
and could approve calls. To prevent that, use a token as described under [HTTP API](#http-api). The
page then asks for it once per browser tab.

The page shows each conversation with its tool calls, inputs, results and retries. It has buttons to
approve or reject a waiting call and to settle one whose outcome is unclear.

## Keep long runs affordable

Every step resends the run's history to the model, so long runs get slow and expensive. Compaction
shortens what the model sees. The full history always stays in the database. Set it for each agent
in `harness.yaml`:

```yaml
compaction:
  strategy: summarize
  trigger_tokens: 20000   # compact when the visible history is about this big
  keep_recent_steps: 5    # never compact the newest steps
```

| Strategy | What the model sees instead of old steps | Extra model calls |
|---|---|---|
| `none` (default) | Everything | None |
| `clear_results` | The calls, without their results | None |
| `drop_steps` | Only the list of actions | None |
| `summarize` | A summary and the list of actions | One each time |
| `"module:function"` | Whatever your function returns | Up to you |

The list of actions comes from the database, not from the model. It covers every hidden call that
could have changed something, including ones a person rejected, so the agent doesn't repeat them
because a summary left them out.

A custom strategy is an async function that takes a `CompactionRequest` and returns `Compacted`.

## Approve risky calls

Give a tool `requires_approval: true` in `harness.yaml`, and the run pauses before that tool is
called for the first time. Tools that aren't listed always need approval. An approval covers one
exact call. A rejection goes back to the agent with your note, and the call is never sent.

```bash
agent-harness approvals
```
```bash
agent-harness approve APPROVAL_ID
```
```bash
agent-harness reject APPROVAL_ID --note "Not today"
```

Approval doesn't change recovery: if an approved `unsafe` call has an unclear outcome, the run
pauses again and is not resent.

## HTTP API

Set `HARNESS_API_TOKEN` to a long random value, for example from `openssl rand -hex 24`, then:

```bash
agent-harness api
```

It listens on `127.0.0.1:8000`, with interactive docs at `/docs`. Send the token as
`Authorization: Bearer TOKEN`.

| Request | Purpose |
|---|---|
| `POST /runs` | Queue a run; an `Idempotency-Key` header makes repeating it safe |
| `GET /runs`, `GET /runs/{id}`, `GET /runs/{id}/steps` | List and inspect runs |
| `GET /runs/{id}/compactions` | When the history was shortened, and what replaced it |
| `POST /conversations` | Start a conversation with an agent |
| `POST /conversations/{id}/messages` | Send a message; takes an `Idempotency-Key` too |
| `GET /conversations/{id}/messages?after=N` | Read turns after turn `N`, each with its reply |
| `GET /conversations`, `GET /conversations/{id}/detail` | List conversations, or get one with its tool calls |
| `GET /agents` | Agents that can hold a conversation |
| `GET /conversations/{id}`, `POST /conversations/{id}/close` | See token use, or stop new messages |
| `GET /approvals` | Calls waiting for a person |
| `POST /approvals/{id}` | `{"decision": "approve"}` or `"reject"`, with an optional `note` |
| `POST /runs/{id}/resolve` | Settle a call whose outcome is unclear, or restart a paused run |
| `POST /runs/{id}/cancel` | Stop before the next step |
| `GET /health` | Check the database; needs no token |

Everyone shares one token, so the API can't tell who approved a call. It has no HTTPS or rate
limiting of its own, so put a reverse proxy in front before exposing it beyond your machine. Never
put a proxy in front of `--no-token`, because its requests would look local.

## Use your own agent and tools

An agent is any object with this method:

```python
async def next_step(self, context: RunContext) -> ToolCall | Finish: ...
```

`context` holds the task, the saved history and the available tools. To get data back after a crash,
such as a model's exact reply, put it in the call's `agent_state`. Raise `NeedsHuman` to pause the
run when trying again can't help, or `RetryLater` to wait for a set time.

Add the agent to `harness.yaml` as `name: module:factory`, point `tool_server` at your MCP server, and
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
| `test_claude.py` | The Claude agent through the real SDK, with a simulated API that costs nothing |
| `test_chat.py` | The OpenAI-style agent used for Gemini, with a simulated API |
| `test_approvals.py`, `test_api.py` | Approvals through crashes and races, and the HTTP API |
| `test_compaction.py` | Each strategy, with crashes, failed summaries and spending limits |
| `test_conversations.py` | Order, duplicates, crashes, approvals and compaction across turns |
| `test_ui.py` | The chat page's routes and security rules |
| `test_crashes.py` | Real workers killed or frozen at each point, for each kind of tool |
| `test_chaos.py` | Several workers under random faults, with fixed seeds |

Every push runs them on GitHub with Python 3.12 and 3.13. Effects are counted from the tool server's
own log, not from the harness's database.

## Performance

On an M2 laptop, with a simulated model and tools:

- **Recovery:** 20 of 20 runs recovered after their worker was killed, in 11.4 s (median) with a
  15 s lease, or 2.1 s with a 2 s lease.
- **Overhead:** about 22 ms per step with every commit forced to the drive.
- **Scaling:** 8 workers finished 3,103 five-step runs per minute, 8.3 times as many as one worker.

See the [benchmarks](docs/BENCHMARKS.md) for the method and its limits.

## Project logs

- [Decision log](docs/DECISIONS.md): what was chosen, why, and what else was considered
- [Conversations](docs/CONVERSATIONS.md): how follow-up messages work
- [Build log](docs/BUILD_LOG.md): what was built, what broke, and what's next

## License

[MIT](LICENSE)
