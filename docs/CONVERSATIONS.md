# Conversations: proposed design

**Status:** proposed on 2026-12-27. Not built.

Today a run is one task and one final answer. This design lets a person send more messages to the
same conversation. Model calls stay stateless: the conversation is saved history in PostgreSQL, and
a worker resends it, compacted if needed, on every call.

## The idea

A **conversation** is an ordered list of messages. Each user message starts one **run**, which is
the durable unit we already have. The run ends with a reply, which is saved as the next message.

```mermaid
sequenceDiagram
    participant U as User
    participant A as API
    participant DB as PostgreSQL
    participant W as Any free worker
    participant M as Model
    U->>A: Message to conversation 123
    A->>DB: Save message and queue a run
    A-->>U: 202 Accepted
    W->>DB: Claim the run, load the history
    W->>M: Summary, recent history, new message
    M-->>W: Tool calls, then a reply
    W->>DB: Save each step, then the reply
    U->>A: Get new messages
```

Leases, retries, approvals and crash recovery then work without changes, because each turn is an
ordinary run.

## Data

| Table | Change |
|---|---|
| `conversations` | New: `id`, `agent`, `status`, `created_at` |
| `messages` | New: `conversation_id`, `position`, `role`, `content`, `run_id`, and a unique client key |
| `runs` | Add `conversation_id`, empty for one-off tasks |
| `compactions` | Belong to a conversation when there is one, so a summary carries over between turns |

## API

| Request | Purpose |
|---|---|
| `POST /conversations` | Start one with an agent |
| `POST /conversations/{id}/messages` | Send a message; `Idempotency-Key` makes repeating it safe |
| `GET /conversations/{id}/messages?after=N` | Read messages after a position |
| `POST /conversations/{id}/close` | Stop accepting messages |

Polling comes first because it always works after a disconnect. Live streaming can be added on top.

## Decisions to make

**1. A message arrives while the agent is still working**

| Option | Effect |
|---|---|
| **Queue it (recommended first)** | Runs after the current turn. Simple and predictable |
| Add it to the current turn | The agent sees it at the next step. Better for "stop, use the other file", and a good second version |
| Cancel and restart | Can leave work half done |

Only one run per conversation may be active, which a unique index in PostgreSQL can enforce. Two
workers could otherwise both reply.

**2. The conversation is paused for approval.** New messages wait in the queue. They must not count as
an approval, even if one says "yes, go ahead": approval stays an explicit action on one exact call.

**3. What a later turn sees.** Everything from earlier turns, compacted by the same settings as today.
Tool calls from earlier turns stay in the runtime's own list of actions, so a new turn knows what
was already done.

**4. Limits.** Step and token limits apply to each turn, plus a total token limit for the
conversation, so a long chat can't spend without end.

**5. Changing model midway.** Not at first. Gemini and Claude save replies in different formats. The
simple way later is to compact everything into a plain-text summary and continue from that.

## Alternatives considered

| Option | Why not |
|---|---|
| One endless run per conversation | It never finishes, so limits, status and results lose their meaning |
| Start a new run with the old answer pasted in | Loses tool results and the list of past actions |
| Let the model provider store the conversation | Ties history and recovery to one provider |

## How we'd test it

- Kill the worker at each point between saving the message and saving the reply: one reply, no
  duplicate actions.
- Send the same message twice: one turn.
- Send several messages at once: they run one at a time, in order.
- Send a message while an approval is waiting: the call stays unapproved.
- Compact in one turn and crash in the next: the summary is reused.
