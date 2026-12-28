"""Command line for running workers and for submitting, inspecting and resolving runs."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from dataclasses import asdict
from uuid import UUID

from .compaction import WritesText, reply_text
from .config import Config
from .engine import Engine
from .gateway import McpGateway
from .models import RunStatus
from .store import InvalidRunState, RequestKeyConflict, Store
from .worker import Worker

DSN_VARIABLE = "HARNESS_DATABASE_URL"
TOKEN_VARIABLE = "HARNESS_API_TOKEN"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent-harness", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate", help="create the database tables")

    worker = commands.add_parser("worker", help="run a worker until stopped")
    worker.add_argument("--config", default="harness.yaml")

    api = commands.add_parser("api", help="serve the HTTP API until stopped")
    api.add_argument("--config", default="harness.yaml")
    api.add_argument("--host", default="127.0.0.1")
    api.add_argument("--port", type=int, default=8000)
    api.add_argument(
        "--no-token", action="store_true", help="ask for no token; only works on this machine"
    )

    submit = commands.add_parser("submit", help="queue a run and print its id")
    submit.add_argument("agent")
    submit.add_argument("input", help="the run's input, as JSON")
    submit.add_argument("--request-key", help="submitting the same key again adds no new run")
    submit.add_argument("--max-steps", type=int, default=50)

    for name, text in (("show", "print a run and its steps"), ("cancel", "stop a run")):
        commands.add_parser(name, help=text).add_argument("run_id", type=UUID)

    chat = commands.add_parser("chat", help="talk to an agent; a worker must be running")
    chat.add_argument("agent", nargs="?", help="start a new conversation with this agent")
    chat.add_argument("--conversation", type=UUID, help="continue this one instead")

    commands.add_parser("approvals", help="list the calls waiting for approval")
    for name, text in (("approve", "allow a waiting call"), ("reject", "refuse a waiting call")):
        decide = commands.add_parser(name, help=text)
        decide.add_argument("approval_id", type=UUID)
        decide.add_argument("--note", help="a reason; the agent sees it on a rejection")

    resolve = commands.add_parser("resolve", help="tell a paused run what to do")
    resolve.add_argument("run_id", type=UUID)
    resolve.add_argument("action", choices=["succeeded", "failed", "retry"])
    resolve.add_argument("--value", help="the step's result, as JSON", default="null")
    return parser


async def _chat(store: Store, agent: str | None, conversation_id: UUID | None) -> None:
    if (agent is None) == (conversation_id is None):
        sys.exit("Give either an agent or --conversation.")
    if conversation_id is None:
        conversation_id = await store.create_conversation(agent)
    else:
        for turn in await store.list_turns(conversation_id, limit=1000):
            print(f"you> {turn['input']}")
            await _show_reply(store, turn["id"])
    print(f"Conversation {conversation_id}. Leave with Ctrl-D.")
    while True:
        try:
            text = (await asyncio.to_thread(input, "you> ")).strip()
        except EOFError:
            print()
            return
        if text:
            await _show_reply(store, await store.send_message(conversation_id, text))


async def _show_reply(store: Store, run_id: UUID) -> None:
    while True:
        run = await store.get_run(run_id)
        match run["status"]:
            case RunStatus.SUCCEEDED:
                print(f"{run['agent']}> {reply_text(run['result'])}")
                return
            case RunStatus.FAILED | RunStatus.CANCELLED:
                print(f"[{run['status']}: {run['reason'] or 'no reason given'}]")
                return
            case RunStatus.PAUSED:
                waiting = await store.pending_approvals(run_id)
                if not waiting:
                    print(f"[paused: {run['reason']}]")
                    print(f"Later messages wait until you resolve or cancel run {run_id}.")
                    return
                call = waiting[0]
                print(f"[wants to call {call['tool']} with {json.dumps(call['arguments'])}]")
                answer = await asyncio.to_thread(input, "Allow this call? [y/N] ")
                approve = answer.strip().lower() in ("y", "yes")
                await store.decide_approval(call["id"], approve=approve)
        await asyncio.sleep(0.3)


async def _run(args: argparse.Namespace, dsn: str) -> None:
    if args.command == "worker":
        config = Config.load(args.config)
        async with (
            Store(dsn, lease_seconds=config.lease_seconds) as store,
            McpGateway(config.tool_server.target()) as gateway,
        ):
            engine = Engine(
                store,
                gateway,
                config.load_agents(),
                config.tools,
                config.unlisted_tools,
                compaction=config.compaction(),
            )
            await Worker(engine, concurrency=config.concurrency).run_forever()
        return
    if args.command == "api":
        import uvicorn

        from .api import LOCAL_HOSTS, create_app

        token = None if args.no_token else os.environ.get(TOKEN_VARIABLE)
        if args.no_token and args.host not in LOCAL_HOSTS:
            sys.exit("--no-token only works on this machine. Drop --host, or use a token.")
        if not args.no_token and not token:
            sys.exit(
                f"Set {TOKEN_VARIABLE} to a long random value that clients must send, "
                "or use --no-token on your own machine."
            )
        config = Config.load(args.config)
        async with Store(dsn) as store:
            chat_agents = [
                name
                for name, agent in config.load_agents().items()
                if isinstance(agent, WritesText)
            ]
            app = create_app(store, agents=config.agents, token=token, chat_agents=chat_agents)
            print(f"Chat page: http://{args.host}:{args.port}/")
            await uvicorn.Server(uvicorn.Config(app, host=args.host, port=args.port)).serve()
        return

    async with Store(dsn) as store:
        match args.command:
            case "migrate":
                await store.migrate()
            case "submit":
                run_id = await store.submit(
                    args.agent,
                    json.loads(args.input),
                    request_key=args.request_key,
                    max_steps=args.max_steps,
                )
                print(run_id)
            case "cancel":
                print(await store.cancel(args.run_id))
            case "chat":
                await _chat(store, args.agent, args.conversation)
            case "approvals":
                print(json.dumps(await store.pending_approvals(), indent=2, default=str))
            case "approve" | "reject":
                approve = args.command == "approve"
                await store.decide_approval(args.approval_id, approve=approve, note=args.note)
            case "resolve":
                await store.resolve(args.run_id, args.action, json.loads(args.value))
            case "show":
                run = await store.get_run(args.run_id)
                fields = ("id", "agent", "status", "reason", "result")
                shown = {field: run[field] for field in fields}
                attempts = await store.attempts(args.run_id)
                shown["steps"] = [
                    {
                        "seq": step.seq,
                        "tool": step.tool,
                        "arguments": step.arguments,
                        "status": step.status,
                        "approval": step.approval,
                        "outcome": step.outcome,
                        "attempts": [a["status"] for a in attempts if a["seq"] == step.seq],
                    }
                    for step in await store.history(args.run_id)
                ]
                shown["compactions"] = [
                    asdict(record) for record in await store.compactions(args.run_id)
                ]
                print(json.dumps(shown, indent=2, default=str))


def main() -> None:
    args = _parser().parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    dsn = os.environ.get(DSN_VARIABLE)
    if not dsn:
        sys.exit(f"Set {DSN_VARIABLE} to a PostgreSQL connection string.")
    try:
        asyncio.run(_run(args, dsn))
    except (KeyboardInterrupt, EOFError):
        pass
    except (InvalidRunState, RequestKeyConflict, json.JSONDecodeError) as error:
        sys.exit(f"error: {error}")
