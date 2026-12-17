import argparse
import asyncio
import os
import sqlite3
import sys
from pathlib import Path

from ..ai.models import Model, ModelCatalog
from ..ai.provider import Chat
from ..ai.types import Chunk
from ..runtime import AgentProfile, GeneralAgent, Host, Permissions, PostgresStore
from ..runtime.budget import Metered
from ..runtime.context import summarizer
from ..runtime.permissions import MODES
from ..runtime.store import Store
from ..runtime.supervisor import Supervisor
from .relay import RedisRelay


async def echo(r):
    yield Chunk(text=r.messages[-1].content, finish="stop")


async def terminal(agent, prompt):
    async def emit(kind, **data):
        if kind == "message_update":
            print(data["delta"], end="", flush=True)
        if kind == "worker_status":
            w = data["worker"]
            print(f"[{w['name']} · {w['stage']}] {w['detail']}", file=sys.stderr)
        if kind == "tool_execution_start":
            print("Calling", data["tool_name"], file=sys.stderr)

    while True:
        try:
            text = prompt or await asyncio.to_thread(input, "tao > ")
        except EOFError:
            return
        if text == "/exit":
            return
        if text.strip() == "/compact":
            try:
                result = await agent.compact()
                if result["changed"]:
                    print(
                        f"已压缩历史，预计从 {result['before']} 降至 {result['after']} tokens"
                    )
                else:
                    print("暂无可压缩的历史")
            except Exception:
                if prompt:
                    raise SystemExit("压缩失败，已保留原消息") from None
                print("压缩失败，已保留原消息", file=sys.stderr)
        elif text:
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
    parser.add_argument("--agent", default="general")
    parser.add_argument("--approval", choices=MODES)
    parser.add_argument("--models-file")
    parser.add_argument("--team", action="store_true")
    parser.add_argument(
        "--supervisor", action="store_true", help="在终端以超级管理模式启动"
    )
    parser.add_argument("--host", action="store_true")
    parser.add_argument("--force-system-prompt")
    args = parser.parse_args()
    if args.serve and args.supervisor:
        parser.error("Web 端请在输入框上方切换超级管理模式")
    if args.serve and (args.files or args.write or args.shell):
        parser.error("local tools are CLI only")
    try:
        profile = AgentProfile.discover(args.agent)
        catalog = ModelCatalog(args.models_file)
        default = resolve_model(args, catalog)
    except ValueError as e:
        parser.error(str(e))
    Path(args.db).parent.mkdir(parents=True, exist_ok=True)
    dsn = os.getenv("TAO_POSTGRES_DSN")
    store = PostgresStore(dsn) if dsn else Store(args.db)
    host = Host(args.db) if args.host else None
    ledger = sqlite3.connect(args.db) if args.budget is not None else None

    prompt_lock = asyncio.Lock()

    async def confirm(tool, values):
        if args.serve or not sys.stdin.isatty():
            return False
        async with prompt_lock:
            return (
                await asyncio.to_thread(input, f"Allow {tool.name} {values!a}? [y/N] ")
                == "y"
            )

    def factory(session, config=default):
        if config is None:
            provider = echo
        else:
            if default is None or (config["provider"], config["base_url"]) != (
                default["provider"],
                default["base_url"],
            ):
                raise ValueError(
                    "model endpoint must match the trusted startup endpoint"
                )
            provider = Chat(
                config["base_url"],
                config["model"],
                os.getenv("TAO_KEY", ""),
                config["provider"] == "anthropic",
            )
        if ledger is not None:
            provider = Metered(provider, ledger, "local", args.budget)
        mode = args.approval or (
            "ask"
            if args.write
            or args.shell
            or args.team
            or args.serve
            or args.supervisor
            or host
            else "read-only"
        )
        return GeneralAgent(
            provider,
            store,
            session,
            root=Path.cwd(),
            profile=profile,
            permissions=Permissions(mode, confirm=confirm),
            host=host,
            team=args.team,
            files=args.files,
            write=args.write,
            execute=args.shell,
            window=args.window or (config["window"] if config else 0),
            model_config=config,
            force_system_prompt=args.force_system_prompt,
            summarize=summarizer(provider) if args.llm_summary else None,
        )

    try:
        if args.serve:
            import uvicorn

            from .web import create_app

            url = os.getenv("TAO_REDIS_URL")
            relay = (
                RedisRelay(url, namespace=os.getenv("TAO_REDIS_NAMESPACE", "tao"))
                if url
                else None
            )
            uvicorn.run(
                create_app(
                    factory,
                    os.environ["TAO_TOKEN"],
                    catalog=catalog,
                    host=host,
                    model_factory=factory,
                    default_config=default,
                    relay=relay,
                ),
                host="127.0.0.1",
                port=8787,
            )
        else:
            agent = factory(args.session)
            if args.supervisor:
                agent = Supervisor(agent, factory)
            asyncio.run(terminal(agent, args.prompt))
    finally:
        store.close()
        if ledger is not None:
            ledger.close()
        if host:
            host.close()


def resolve_model(args, catalog):
    if args.provider == "echo":
        return None
    if not args.model:
        raise ValueError("set --model or TAO_MODEL")
    if not (os.getenv("TAO_KEY") or args.url):
        raise ValueError("set TAO_KEY or TAO_URL")
    try:
        config = catalog.get(args.model)
    except KeyError:
        if args.model in catalog.defaults:
            raise ValueError("model is disabled") from None
        url = (
            "https://api.anthropic.com/v1"
            if args.provider == "anthropic"
            else "https://api.openai.com/v1"
        )
        config = Model(
            id=args.model, model=args.model, base_url=url, provider=args.provider
        ).model_dump()
    if args.url:
        config = Model.model_validate({**config, "base_url": args.url}).model_dump()
    elif config["base_url"] != (
        "https://api.anthropic.com/v1"
        if config["provider"] == "anthropic"
        else "https://api.openai.com/v1"
    ):
        raise ValueError("set TAO_URL explicitly to trust a custom endpoint")
    return config
