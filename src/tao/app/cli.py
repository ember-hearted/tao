import argparse
import asyncio
import os
import sys
from pathlib import Path

from ..agent.loop import Agent
from ..ai.provider import Chat
from ..ai.types import Chunk
from ..coding.tools import shell, workspace
from ..runtime.budget import Metered
from ..runtime.context import prune, summarizer
from ..runtime.store import Store


async def echo(r):
    yield Chunk(text=r.messages[-1].content, finish="stop")


async def terminal(agent, prompt):
    async def emit(kind, **data):
        if kind == "message_update":
            print(data["delta"], end="", flush=True)
        if kind == "tool_execution_start":
            print("Calling", data["tool_name"], file=sys.stderr)

    while True:
        try:
            text = prompt or await asyncio.to_thread(input, "tao > ")
        except EOFError:
            return
        if text == "/exit":
            return
        if text:
            await agent.run(text, emit)
            print()
        if prompt:
            return


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("prompt", nargs="?")
    parser.add_argument("--session", default="default")
    parser.add_argument("--db", default=".tao/events.db")
    parser.add_argument(
        "--provider", choices=["openai", "anthropic", "echo"], default="openai"
    )
    parser.add_argument("--model", default=os.getenv("TAO_MODEL"))
    parser.add_argument("--url", default=os.getenv("TAO_URL"))
    parser.add_argument("--window", type=int, default=0)
    parser.add_argument("--budget", type=int)
    parser.add_argument("--llm-summary", action="store_true")
    parser.add_argument("--serve", action="store_true")
    for name in ("files", "write", "shell"):
        parser.add_argument("--" + name, action="store_true")
    args = parser.parse_args()
    if args.serve and (args.files or args.write or args.shell):
        parser.error("local tools are CLI only")
    if args.provider == "echo":
        provider = echo
    else:
        anthropic = args.provider == "anthropic"
        key = os.getenv("TAO_KEY", "")
        if not args.model or not (key or args.url):
            parser.error("set TAO_MODEL and TAO_KEY or TAO_URL")
        url = args.url or (
            "https://api.anthropic.com/v1" if anthropic else "https://api.openai.com/v1"
        )
        provider = Chat(url, args.model, key, anthropic)
    Path(args.db).parent.mkdir(parents=True, exist_ok=True)
    store = Store(args.db)
    if args.budget is not None:
        provider = Metered(provider, store.db, "local", args.budget)
    tools = workspace(".") if args.files or args.write else []
    if not args.write:
        tools = [t for t in tools if t.read_only]
    if args.shell:
        tools.append(shell())

    async def confirm(tool, values):
        if tool.read_only:
            return True
        return (
            sys.stdin.isatty()
            and await asyncio.to_thread(input, f"Allow {tool.name} {values!a}? [y/N] ")
            == "y"
        )

    def factory(session):
        agent = Agent(
            provider,
            store,
            session,
            tools=tools,
            authorize=confirm,
            window=args.window,
            summarize=summarizer(provider) if args.llm_summary else None,
        )
        agent.on("transform_context", prune)
        return agent

    try:
        if args.serve:
            import uvicorn

            from .web import create_app

            uvicorn.run(
                create_app(factory, os.environ["TAO_TOKEN"]),
                host="127.0.0.1",
                port=8787,
            )
        else:
            asyncio.run(terminal(factory(args.session), args.prompt))
    finally:
        store.close()
