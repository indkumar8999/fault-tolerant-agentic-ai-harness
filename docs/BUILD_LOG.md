# Build log

Newest first. Each entry says what was built, how it was checked, what broke, and what's next.

## 2026-12-28: Pictures in the README

**Built:** a highlights section with four screenshots of the chat page. A script stood in for the
model. The crashes were real: a worker was killed with `SIGKILL` during two tool calls.

**Found and fixed:** a call whose worker had died was labelled "Running" while the page asked whether
it had worked. It now says "Outcome unclear".

## 2026-12-28: Chat page without a token

**Built:** `agent-harness api --no-token`, so the chat page opens straight away on your own machine.
The page now asks for a token only if the API wants one.

**Checked:** 241 tests pass, 14 of them new. They cover every route refusing requests from other
websites and other host names. Also tried in a browser: without a token the page opens to the chats;
with one it asks, refuses a wrong token and remembers the right one after a reload.

## 2026-12-28: Chat page

**Built:** a chat page served by the API (`src/agent_harness/ui`), with routes to list conversations
and to get one with its tool calls, approvals and summaries.

**Checked:** 227 tests pass, 7 of them new. Also tried by hand in a browser, in light, dark and phone
layouts:
- With Gemini, the worker was killed while Gemini was slow to answer. A new one finished the turn,
  and the counter changed once.
- With a simulated model: rejecting a call with a reason, approving one, settling an unclear outcome
  and viewing a summary.
- Text containing HTML was shown as plain text.

**Found and fixed:** a chat waiting for approval was listed as "Queued" if another message had been
sent after it. It now says "Needs you".

**Not covered:** the page's own JavaScript has no automated tests, and replies don't appear word by
word.

## 2026-12-28: Ready for GitHub

**Built:** a workflow that lints and runs all the tests on every push (`.github/workflows/tests.yml`).

**Checked**
- No API keys or local paths in any commit.
- A fresh copy installs and passes all 220 tests on Python 3.12 and 3.13, with no API keys set.
- Benchmarks rerun after compaction and conversations: 22 ms per step (was 21), the same scaling, and
  a ceiling about 12% lower.

**First run on GitHub:** every job passed on Linux, with nothing to fix.

**Next**
1. Publish, then fix anything the first workflow run finds
2. Kubernetes as a test workload

## 2026-12-27: Conversations

**Built**
- Conversations, where each message is a run (`conversations` table, routes under `/conversations`)
- One history across turns, with compaction and the list of past actions covering all of it
- `agent-harness chat`, which asks before each call that needs approval

**Checked:** 220 tests pass, 20 of them new. Five deliberate bugs are caught: turns running out of
order, unlocked sending, losing the model's exact reply, hiding unfinished calls, and compacting the
message being answered.

**Live check** through the API with Gemini, using 8 requests and 4,560 tokens for 5 messages:
- The worker was killed after the second message. A new one still knew the user's chosen name and the
  counter's total.
- A call was waiting for approval when the user typed "Yes, go ahead, I approve it." Nothing was
  sent until the real approval. It was then sent once.

**Found and fixed**
- The first design had a separate messages table. Using the run itself removed a point where a crash
  could separate a reply from its run.
- The first tests missed the case where one long turn hides its own message. There is now a test.

**Not tested yet:** conversations with the real Claude API
and very long conversations. Each turn loads the whole saved history, which will get slower as it
grows. The benchmarks haven't been rerun properly since compaction and conversations added a query
to each step.

**Next**
1. Kubernetes as a test workload
2. Publish to GitHub, with the tests running on each push

## 2026-12-27: Compaction

**Built**
- History compaction with four settings and room for custom ones (`compaction.py`), chosen for each
  agent in `harness.yaml`
- A design for conversations, not built yet ([CONVERSATIONS.md](CONVERSATIONS.md))

**Checked:** 200 tests pass, 22 of them new. Four deliberate bugs are caught: dropping the list of
actions, resending old Claude thinking, forgetting hidden spending, and compacting too often.

**Live comparison** on Gemini: read 8 bulky records, log each one, then report every price and the
total. One run each, compacting at about 2,000 tokens.

| Strategy | Finished? | Answer | Tokens | Biggest request | Repeated actions |
|---|---|---|---|---|---|
| `none` | Yes | All correct | 54,591 | 5,712 | 0 |
| `summarize` | Yes | All correct | 38,179 | 3,234 | 0 |
| `clear_results` | Stopped by the test's request cap | - | - | - | 0 |
| `drop_steps` | No: kept rereading records until the cap | - | 56,933 | 3,114 | 0 |

**Learned**
- One summary wrongly said the logging was still to do for all 8 items. The runtime's list showed it
  was done, and nothing was logged twice. That is the failure the list is there for.
- Gemini's free tier allows 15 requests a minute for this model. Runs waited about a minute and
  continued by themselves.

**Found and fixed**
- Gemini sometimes sends a 429 without a waiting time, which counted as a failure. It now waits 30 s.
- With large recent results, the first version made a new summary on almost every step.

**Not tested yet:** compaction with the real Claude API, and summaries over hundreds of steps.

**Next**
1. Conversations
2. Kubernetes as a test workload

## 2026-12-27: HTTP API and approvals

**Built**
- Approval before a call, saved with its step (`requires_approval` in `harness.yaml`)
- HTTP API with a token (`api.py`), and `approvals`, `approve`, `reject` and `api` commands

**Checked:** 178 tests pass, 34 of them new. Three deliberate bugs in the approval code are caught.

**Live check** with real API and worker processes and Gemini, using 5 free requests: one message was
approved and one rejected, with the worker killed while both were waiting. The approved message was
sent once. The rejected one was never sent, and the agent said so.

**Found and fixed**
- The tool server inherited the worker's environment, including API keys. It no longer does.
- The API's token check was defined where FastAPI couldn't find it, so it refused every request.
- Two approval tests passed even with the code they covered broken. One never reached the check, and
  the other's "simultaneous" answers ran one after another. Both are now fixed.

**Not done:** user accounts, HTTPS, rate limiting, and approvals that expire.

**Next**
1. Kubernetes as a test workload
2. Publish to GitHub, with the tests running on each push

## 2026-12-27: Benchmarks

**Built:** `benchmarks/bench.py`, which measures recovery time, overhead per step, throughput and
the ceiling. The results are in [BENCHMARKS.md](BENCHMARKS.md).

**Checked:** the main measurements were run twice and agreed closely. The script also fails if a run
is lost, a healthy run is claimed twice, or the standby takes a run before the kill.

**Learned**
- Recovery time follows the lease length, as the design predicted.
- The first overhead figure, 1.5 ms, was flattering: macOS doesn't force commits to the drive by
  default. With that turned on it is 21 ms.

**Next**
1. The HTTP API, with approval before risky calls
2. Kubernetes as a test workload

## 2026-12-27: Gemini agent and first live runs

**Built**
- An agent for any OpenAI-style chat API, set up for Gemini's free tier (`chat.py`)
- `RetryLater`, for waits that survive a restart

**Live results** on `gemini-3.1-flash-lite`: 3 of 3 tasks succeeded, with 16 requests, about 8,300
tokens and no charge expected on the free tier. The database and tools were real; the crash and
the lost response were injected.

| Task | What happened | Result |
|---|---|---|
| Normal | 6 tool calls | Right answer, 5.1 s |
| Worker crash after a tool acted | The next worker retried with the same key | Counter correct, no duplicate |
| Lost response from an unsafe tool | Paused, was resolved, continued | Message sent once |

One request also hung for 60 seconds by itself. The run timed it out, asked again and finished.

**Checked:** 144 tests pass, 16 of them new.

**Learned**
- Free-tier replies usually took about half a second, but two took 15 and 35 seconds.
- `gemini-2.5-flash-lite` returns 404 for new users, though it still appears in the model list.
- Gemini doesn't report free-tier limits in its replies. They are only shown in AI Studio.

**Not measured:** recovery time. The script's figure included a slow model reply, so it was dropped.
Three tasks are also too few to claim a success rate.

**Next**
1. Measure recovery time and overhead per step with the scripted agent, which needs no quota
2. The HTTP API, with approval before risky calls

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

**First live attempt:** the API key worked, but the account had no credits, so Claude rejected every
request with a 400 error. The runs paused with that reason, as designed, and made no tool calls.

**Not tested yet:** a real reply from Claude. That means real cost, cache hits and how well Haiku
chooses tools are all unknown.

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
