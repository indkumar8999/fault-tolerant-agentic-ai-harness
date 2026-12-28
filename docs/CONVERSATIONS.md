# Conversations: proposed design

**Status:** built on 2026-12-27, with the changes below.

A run is one task and one final answer. A conversation lets a person send more messages with the
earlier context kept. Model calls stay stateless: the conversation is saved history in PostgreSQL,
and a worker resends it, compacted if needed, on every call.

## What changed from the first design

- **No messages table.** Each message starts a run, so the run's input is the message and its result
  is the reply. Saving the reply and finishing the run are one commit, so neither can happen alone.
- **A summary belongs to the run that made it**, and later turns find it through the conversation.
- **The total token limit is checked when a message is sent.** Turns already sent can go past it by
  up to their own run limits.
- **The message being answered is never compacted**, even when its own steps are.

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
    A->>DB: Save the message as a queued run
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
| `conversations` | New: `id`, `agent`, `status`, `max_tokens`, `created_at` |
| `runs` | Added `conversation_id`, `turn`, and the model's exact reply, `reply_state` |
| `compactions` | Positions now count messages as well as steps |

## API

| Request | Purpose |
|---|---|
| `POST /conversations` | Start one with an agent |
| `POST /conversations/{id}/messages` | Send a message; `Idempotency-Key` makes repeating it safe |
| `GET /conversations/{id}/messages?after=N` | Read turns after turn `N`, each with its reply |
| `GET /conversations/{id}` | Status and tokens used |
| `POST /conversations/{id}/close` | Stop accepting messages |

Polling comes first because it always works after a disconnect. Live streaming can be added on top.

## Decisions

**1. A message arrives while the agent is still working**

| Option | Effect |
|---|---|
| **Queue it (chosen)** | Runs after the current turn. Simple and predictable |
| Add it to the current turn | The agent sees it at the next step. Better for "stop, use the other file", and a good second version |
| Cancel and restart | Can leave work half done |

A run can only be claimed once every earlier turn has finished. A unique index in PostgreSQL also
makes two running turns in one conversation impossible.

**2. The conversation is paused for approval.** New messages wait in the queue. They must not count as
an approval, even if one says "yes, go ahead": approval stays an explicit action on one exact call.

**3. What a later turn sees.** Everything from earlier turns, compacted by the same settings as today.
Tool calls from earlier turns stay in the runtime's own list of actions, so a new turn knows what
was already done.

**4. Limits.** Step and token limits apply to each turn, plus a total token limit for the
conversation.

**5. Changing model midway.** Not at first. Gemini and Claude save replies in different formats. The
simple way later is to compact everything into a plain-text summary and continue from that.

## Alternatives considered

| Option | Why not |
|---|---|
| One endless run per conversation | It never finishes, so limits, status and results lose their meaning |
| Start a new run with the old answer pasted in | Loses tool results and the list of past actions |
| Let the model provider store the conversation | Ties history and recovery to one provider |

## How it's tested

- Crash the worker at each point of a later turn: one reply, no duplicate actions.
- Send the same message twice: one turn.
- Send several messages at once: they run one at a time, in order.
- Send a message while an approval is waiting: the call stays unapproved.
- Compact over many turns: every message is shown or summarised, and every action is listed.
- Cancel a turn with an unfinished call: later turns are told whether it may have worked.
