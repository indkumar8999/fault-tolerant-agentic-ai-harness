# Decision log

Newest last. Don't rewrite an old decision: add a new one that says which it replaces.

## 1. The product is the runtime, not an agent (2026-12-27)

**Decision:** Build a generic fault-tolerant harness. Kubernetes is one later test workload.
**Why:** The runtime is reusable, and it can be tested without a cluster.
**Instead of:** A Kubernetes incident-response agent.

## 2. PostgreSQL holds both state and queue (2026-12-27)

**Decision:** Runs, steps, attempts and leases live in Postgres. Workers claim runs with
`FOR UPDATE SKIP LOCKED`.
**Why:** State and queue change in one transaction, and there is only one system to run.
**Instead of:** Temporal, which is more mature but would replace the part this project exists to
build. Redis, SQS or Kafka, which add a second system to keep in sync.

## 3. Leases with fencing tokens (2026-12-27)

**Decision:** Each claim raises a run's token. Every worker write checks the token in the same
transaction, which also renews the lease.
**Why:** A frozen worker can wake up after another has taken over. A lease alone wouldn't stop
its writes.
**Limit:** Outside tools don't know about the token, so fencing can't stop a call already sent.
Decision 9 narrows that gap, and recovery policies handle the rest.

## 4. Save the decision, then the intent, then the outcome (2026-12-27)

**Decision:** Three separate commits per step.
**Why:** Models may answer differently each time, so a retry must reuse the saved decision. A
saved intent tells recovery that a call *may* have happened.
**Instead of:** Saving only results, which hides an action that completed just before a crash.

## 5. A recovery policy per tool, unsafe by default (2026-12-27)

**Decision:** `read_only`, `idempotent`, `checkable` or `unsafe`, set in config. Unlisted tools
are unsafe.
**Why:** The runtime can't know whether repeating a call is safe.
**MCP hints are ignored:** the SDK itself says never to base decisions on annotations from
untrusted servers.

## 6. "Not found" only counts once the call can't land any more (2026-12-27)

**Decision:** Before retrying a checkable call, wait for its timeout plus `settle_seconds`. If
the worker vanished, also wait one lease, because it may have frozen before sending.
**Why:** A status check can say "not found" while the original call is still on its way.
**Limit:** `settle_seconds` is an assumption about the tool, not something we can prove.

## 7. "Never sent" is different from "unknown" (2026-12-27)

**Decision:** If the tool server can't be reached, retry even an unsafe tool. If an earlier
attempt at the same step was unclear, the step stays unknown.
**Why:** Nothing can have happened when nothing was sent, so pausing would waste a person's time.

## 8. A tool's own error is a known outcome (2026-12-27)

**Decision:** Save errors a tool returns as failed, and let the agent decide what to do next. If
an earlier attempt was unclear, the outcome says so.
**Limit:** A tool that fails halfway may leave partial effects. Only the tool can report those.

## 9. Check the lease just before sending (2026-12-27)

**Decision:** The tool gateway runs the lease check after connecting, right before the request.
**Why:** The first version checked before connecting, and connecting can be slow.

## 10. The agent runs inside the worker (2026-12-27)

**Decision:** An agent is a Python object with one method, not a separate service.
**Why:** A service adds a network hop and another failure mode, with no benefit yet.

## 11. Stage 1 leaves some things out on purpose (2026-12-27)

**Decision:** No HTTP API, LLM agent, approval before a call, metrics, or multiple MCP servers per
worker. The CLI covers submitting, inspecting and resolving runs.
**Why:** Recovery had to be proven first. Schema changes also have no migration tool yet:
`migrate` only creates missing tables.

## 12. Claude Haiku 5.5 at low effort (2026-12-27)

**Decision:** The built-in LLM agent uses `claude-haiku-5-5`, with prompt caching on.
**Why:** The owner asked for the least costly model. At $0.10 / $0.50 per million tokens, it costs a
tenth of the next cheapest current model, Haiku 4.5 ($1 / $5).
**Watch for:** Prompts over 100,000 tokens cost five times as much. If Haiku makes poor choices on
real tasks, try a higher effort before a bigger model. Both are set in `harness.yaml`.

## 13. Save the model's exact reply with its decision (2026-12-27)

**Decision:** A decision can carry `agent_state`, saved in the same commit and returned unchanged.
The Claude agent keeps Claude's full reply there.
**Why:** Claude needs its thinking blocks and tool call back unmodified, so a new worker can't
continue the conversation from the tool name and arguments alone.
**Detail:** The column is `json`, not `jsonb`, because `jsonb` reorders keys.

## 14. One tool call per step (2026-12-27)

**Decision:** Turn off Claude's parallel tool calls.
**Why:** Each step has one decision, one intent and one outcome, which keeps recovery simple.
**Cost:** More model calls for tasks that could run tools side by side.

## 15. Pause when only a person can fix it (2026-12-27)

**Decision:** Agents raise `NeedsHuman` for a rejected key, a refusal, or a run over its token limit.
The run pauses with its progress saved. Rate limits and server errors are still retried.
**Why:** Retrying a bad key can't work, and failing the run would throw away finished steps.
**Limit:** The token count only includes saved steps. A reply lost in a crash is billed but not
counted.

## 16. The model never sees idempotency keys (2026-12-27)

**Decision:** Remove a tool's `key_argument` from the schema shown to the agent.
**Why:** The runtime supplies the key. A key made up by the model could change on a retry.

## 17. Gemini's free tier for live runs (2026-12-27)

**Decision:** Use `gemini-3.1-flash-lite` for live runs. Keep the Claude agent for later.
**Why:** The owner doesn't want to pay for now, and the Claude API has no free tier.
**Instead of:** `gemini-2.5-flash-lite`, which is cheaper when paid for but closed to new users. A
local model with Ollama, which is slower and a large download.
**Watch for:** Google lists May 7, 2027 as this model's earliest shutdown date, and suggests
`gemini-3.5-flash-lite` after it.

## 18. One agent for every OpenAI-style API (2026-12-27)

**Decision:** `ChatAgent` takes a URL, a model and the name of a key variable.
**Why:** Gemini, Ollama and many others accept this format, so changing provider is a setting.
**Detail:** Not every provider can turn off parallel tool calls. If several arrive, only the first
is saved and run, and the model can ask for the rest again.

## 19. Rate limits are waits, not failures (2026-12-27)

**Decision:** Agents raise `RetryLater` with the provider's own delay. The wake-up time is saved,
no worker is held, and it doesn't count as a failure. After a daily limit, try again every hour.
**Why:** Before this, about 15 seconds of rate limiting ended a run.

## 20. Repeated agent failures pause the run (2026-12-27)

**Decision:** After five failures in a row, pause instead of failing. Extends decision 15.
**Why:** The cause is often an outage, and the finished steps are still good.

## 21. Don't optimise the step loop yet (2026-12-27)

**Decision:** Keep separate commits for each part of a step, and reread the history each time.
**Why:** The harness adds about 21 ms per step, while a model reply takes hundreds of milliseconds
or more. Merging commits would save little and weaken recovery.
**Revisit when:** Tools and models are fast enough for 21 ms to matter, or tool results are large.

## 22. Keep the 15-second lease (2026-12-27)

**Decision:** Leave `lease_seconds: 15` in `harness.yaml`, and treat it as the setting for recovery
speed.
**Why:** Recovery takes about one lease. A shorter one recovers sooner but is more likely to take
runs from workers that are only slow. 15 seconds suits tasks that take minutes.

## 23. Approval is separate from recovery (2026-12-27)

**Decision:** `requires_approval` decides whether to ask *before* a call. `recovery` decides what to
do when its outcome is unclear. An approved call is still never blindly retried.
**Why:** They answer different questions. Repeating a delete may be safe, yet still need a yes.
**Default:** In `harness.yaml`, unlisted tools need approval, because nobody has judged them yet.

## 24. An approval belongs to one saved step (2026-12-27)

**Decision:** Each approval points to one step, whose tool and arguments never change once saved.
**Why:** What was approved is exactly what is sent, even after a crash. The first answer wins, and
`resolve` can't be used to get around a waiting approval.

## 25. The API changes saved state and nothing else (2026-12-27)

**Decision:** FastAPI in a separate process that shares only the database with the workers.
**Why:** The API and the workers can fail, restart and scale separately. No request waits for an
agent.
**Changed from the first design:** approving a call and resolving an unclear outcome are separate
routes, because they mean different things.

## 26. One shared token (2026-12-27)

**Decision:** Every route except `/health` and the docs pages, which hold no run data, needs
`HARNESS_API_TOKEN`. The API won't start without it and listens only on this machine by default.
**Why:** Anyone who can call it can approve actions.
**Limit:** There are no user accounts, so approvals don't record who decided.
**Changed by:** decision 40, which adds a mode without a token for one machine.

## 27. The tool server doesn't get the worker's secrets (2026-12-27)

**Decision:** Pass it only the variables in its own `env` config, plus basics such as `PATH`.
**Why:** It used to inherit everything, so a tool could have read API keys, or the token and
approved its own calls.

## 28. Compaction changes the view, never the record (2026-12-27)

**Decision:** Save each compaction next to the step log, and rebuild the shortened history from both.
**Why:** Nothing is lost for debugging or recovery, and a new worker shows the model exactly the same
history. That also keeps provider caching working between compactions.

## 29. Strategies are chosen in config (2026-12-27)

**Decision:** The runtime decides *when* to compact and saves the result. A strategy only decides
*what* replaces the old steps. Each is one async function, named in `harness.yaml` for each agent,
and a mistake in the name stops the worker at start-up.
**Instead of:** Provider features such as Claude's server-side compaction, which can't be shared
between models or saved by us in the same way. Searching old steps on demand is possible later as a
custom strategy plus a tool.

## 30. The runtime lists past actions itself (2026-12-27)

**Decision:** Add a list of hidden calls that may have changed something, read from the database.
**Why:** A summary can leave out an action, and an agent that forgets one may repeat it.
**Limit:** It holds the latest 100, and cuts long arguments.

## 31. Remove Claude's thinking from steps kept through a compaction (2026-12-27)

**Decision:** Steps decided before the latest compaction are resent without thinking blocks.
**Why:** Claude checks that a thinking block follows the exact history it was written for, and
compaction changes that history.

## 32. Compact only when it frees enough (2026-12-27)

**Decision:** Skip it unless it frees a quarter of the trigger size, and half as much as it keeps.
**Why:** When recent results alone are large, the first version made a new summary on almost every
step.

## 33. Summarize by default in the shipped config (2026-12-27)

**Decision:** `harness.yaml` uses `summarize` for both LLM agents. The code's own default is `none`.
**Why:** In the live comparison it kept every fact the task needed and used 30% fewer tokens than no
compaction. `drop_steps` had to keep reading the same records again. See the build log.
**Watch for:** That was one task and one run each, so it is a hint and not proof.

## 34. A turn of a conversation is a run (2026-12-27)

**Decision:** Store no separate messages. A turn's message is the run's input and its reply is the
run's result.
**Why:** Leases, crash recovery, approvals and limits apply unchanged, and the reply is saved in the
same commit that finishes the run.
**Instead of:** The messages table in the first design, which would have needed keeping in step.

## 35. One turn at a time, in order (2026-12-27)

**Decision:** A turn can't start until every earlier one has finished, failed or been cancelled.
**Why:** Each reply depends on the one before it.
**Cost:** A turn waiting for approval holds up the rest of its conversation, but no other.

## 36. Chat text is never an approval (2026-12-27)

**Decision:** Only an explicit answer to one exact call approves it. Messages sent meanwhile wait.
**Why:** "Yes, go ahead" doesn't say what is being approved, and a model shouldn't interpret it.

## 37. Tests on GitHub use no API keys (2026-12-28)

**Decision:** Every push and pull request runs the full suite against simulated models.
**Why:** It is free and repeatable, and a pull request from a stranger can't reach a secret, because
there are none.
**Limit:** Live model runs stay manual and are recorded in the build log.

## 38. The API serves a plain chat page (2026-12-28)

**Decision:** Three static files with no framework or build step, served by the API and refreshed
every second.
**Why:** There is nothing extra to run, deploy or keep up to date, and the page uses only the public
API.
**Instead of:** A separate UI server, or live streaming, which would change how agents call models.

## 39. The page treats everything it shows as untrusted (2026-12-28)

**Decision:** Text is only ever added as text, never as HTML. A strict content policy allows only the
page's own files, and no other site can put the page in a frame.
**Why:** Replies and tool results can contain anything, and this page has an Approve button.
**Limit:** The token stays in the browser tab, so anyone using that tab can approve calls.

## 40. An optional mode without a token, for one machine (2026-12-28)

**Decision:** `agent-harness api --no-token` opens the chat page without asking for anything. It only
listens on this machine, and refuses requests that came from another website or used another host
name.
**Why:** Typing a token to use your own machine is a nuisance. A browser can't read
`HARNESS_API_TOKEN`, and putting the token in the page would give it to anything that loads the page.
**Why a flag:** Forgetting to set the token must not open the API by accident.
**Limit:** Any program on the machine can approve calls, including tools an agent runs. Use a token
where that matters.
