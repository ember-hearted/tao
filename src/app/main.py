from __future__ import annotations

import argparse
import asyncio
import sys
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from typing import cast

from agent.mcp import McpError, McpServers
from agent.permissions import APPROVAL_MODES, ApprovalMode
from agent.profile import AgentProfile
from agent.session import SessionBackend
from ai.providers.config import ProviderError, load_providers
from ai.sse import EventRelay

from .agents import resolve_profile
from .client import Client, ClientError
from .event_bus import event_bus_factory
from .print_mode import PrintOptions, run_print
from .repl import THINKING_LEVELS, ReplOptions, run_repl
from .settings import (
    APPROVAL_WARNING,
    DEFAULT_APPROVAL,
    approval_mode,
    configure_tools,
    event_relay,
    load_settings,
    mcp_servers,
    session_backend,
)
from .web import DEFAULT_FORMAT, DEFAULT_PORT, HOST, ServeOptions, format_names, run_web

DEFAULT_PROVIDER = "tai-test"
DEFAULT_MODEL = "deepseek-v4.1-flash-1017"


class _ShellArgs(argparse.Namespace):
    url: str
    workspace: str

    command: str
    prompt: str | None
    agent: str | AgentProfile
    backend: SessionBackend
    session_backend: str | None
    sessions_dir: str | None
    database: str | None
    relay: str | None
    redis_url: str | None
    redis_prefix: str | None
    events: EventRelay | None
    no_mcp: bool
    provider: str
    model: str
    thinking: str | None
    session: str | None
    new: bool
    continue_latest: bool
    cwd: str
    system: str
    timeout: float
    approval_arg: ApprovalMode | None
    approval: ApprovalMode
    sandbox: bool
    approval_locked: bool
    extension: list[str]
    skills: list[str]
    host: str
    port: int
    format_name: str
    config: str | None


def _add_common_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--provider",
        default=None,
        help="供应商 id; 缺省优先默认供应商, 不在 models.json 里时用第一个可用供应商",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="模型 id; 缺省优先默认模型, 不在所选供应商里时用它的第一个模型",
    )
    parser.add_argument(
        "--thinking",
        choices=THINKING_LEVELS,
        default=None,
        help="思考档位; Web 新会话默认 high, print/run 缺省由供应商决定",
    )
    parser.add_argument("--session-backend", choices=("jsonl", "sqlite", "postgres", "pg"))
    parser.add_argument("--sessions-dir")
    parser.add_argument("--database", help="SQLite 文件路径或 PostgreSQL DSN")
    parser.add_argument("--no-mcp", action="store_true")
    parser.add_argument(
        "--agent",
        default="default",
        help="领域 agent: 内置名 default, 或外部声明文件/目录路径",
    )
    parser.add_argument("--system", default="", help="覆盖领域系统提示")
    parser.add_argument("--timeout", type=float, default=60.0, help="请求超时秒数")
    parser.add_argument(
        "--approval",
        dest="approval_arg",
        type=approval_mode,
        choices=APPROVAL_MODES,
        default=None,
        help=(
            "read-only 只读, workspace-write 工作区放行 (默认), "
            f"{APPROVAL_WARNING} 显式指定将锁定审批模式。"
            "兼容 ask、allow; 旧值 full-access、danger-full-access 并入 bypass。"
        ),
    )
    parser.add_argument(
        "--extension",
        action="append",
        default=[],
        help="扩展目录, 可重复; 缺省自动加载 ~/.tao/extensions 与 <cwd>/.tao/extensions",
    )
    parser.add_argument("--skills", action="append", default=[], help="技能目录, 可重复")
    parser.add_argument(
        "--sandbox",
        action="store_true",
        help="启用可选执行沙箱 (实验性); 默认关闭",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tao",
        description="tao 应用层. ACP、执行沙箱与 IM 为开发中 / 实验性.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    tui = commands.add_parser("tui", help="在当前目录启动独立全屏终端")
    attach = commands.add_parser("attach", help="通过全屏终端连接常驻服务")
    acp = commands.add_parser("acp", help="通过标准输入输出接入 ACP 编辑器 (开发中 / 实验性)")
    for client in (attach, acp):
        client.add_argument(
            "--url", default=f"http://{HOST}:{DEFAULT_PORT}", help="本机 tao serve 地址"
        )
        client.add_argument("--workspace", default="main", help="已打开工作区的 ID (默认 main)")
    printer = commands.add_parser("print", help="一次性打印模式")
    printer.add_argument("prompt", nargs="?", default=None, help="要发送的 prompt; 缺省读 stdin")
    printer.add_argument("--session", default=None, help="会话文件路径; 给了就续跑")
    runner = commands.add_parser("run", help="行式 REPL")
    im = commands.add_parser("im", help="飞书 / Lark IM 常驻入口 (开发中 / 实验性)")
    im.add_argument(
        "--config",
        default=None,
        help="IM 配置文件路径 (默认 <cwd>/.tao/im/config.json, 没有则用 ~/.tao/im/config.json)",
    )
    im.add_argument(
        "--list-chats",
        action="store_true",
        help="列出机器人所在的群与成员 open_id 后退出",
    )
    im.add_argument(
        "--discover",
        action="store_true",
        help="监听一条消息并打印 chat_id / open_id 后退出 (只用私聊时用这个)",
    )
    server = commands.add_parser("serve", aliases=["web"], help="常驻服务与 Web 界面")
    for shell in (runner, tui, server):
        session = shell.add_mutually_exclusive_group()
        session.add_argument("--session", default=None, help="会话文件路径; 给了就续跑")
        session.add_argument(
            "--continue", dest="continue_latest", action="store_true", help="续跑最近一个会话文件"
        )
        session.add_argument("--new", action="store_true", help="新建会话, 不删旧文件")
    for shell in (printer, runner, server, im):
        shell.add_argument("--cwd", default=".", help="工作目录")
    for shell in (printer, runner, tui, server, im):
        _add_common_options(shell)
    server.add_argument("--relay", choices=("memory", "redis"))
    server.add_argument("--redis-url")
    server.add_argument("--redis-prefix")
    server.add_argument("--host", default=HOST, help="监听地址")
    server.add_argument("--port", type=int, default=DEFAULT_PORT, help="监听端口; 0 为随机端口")
    server.add_argument(
        "--format",
        dest="format_name",
        choices=format_names(),
        default=None,
        help="SSE 线协议名",
    )
    return parser


def _skills_option(args: _ShellArgs) -> tuple[str, ...] | None:
    """没给 --skills 返回 None, 让外壳按默认根发现; 给了就只按给定根加载."""
    return tuple(args.skills) if args.skills else None


def resolve_model_selection(
    provider: str | None,
    model: str | None,
    *,
    allow_empty: bool = False,
) -> tuple[str, str]:
    """把缺省的 --provider/--model 解析成 models.json 里存在的组合.

    两个都显式给出时原样返回, 由 create_stream 校验, 这样测试替身与自定义
    供应商不会被 main 提前拦住. 只缺一半时补齐那一半; 两个都缺时优先
    DEFAULT_PROVIDER/DEFAULT_MODEL, 默认模型被改名或删除后退回该供应商的
    第一个模型, 再退回按 id 排序的第一个有模型的供应商. allow_empty 时没有
    任何可用模型返回空组合, 供 Web 启动后到设置页配置.
    """
    if provider is not None and model is not None:
        return provider, model
    configs = load_providers()
    if provider is None and model is None:
        preferred = configs.get(DEFAULT_PROVIDER)
        if preferred is not None and preferred.models:
            ids = [item.id for item in preferred.models]
            return preferred.id, DEFAULT_MODEL if DEFAULT_MODEL in ids else ids[0]
        for provider_id in sorted(configs):
            config = configs[provider_id]
            if config.models:
                return config.id, config.models[0].id
        if allow_empty:
            return "", ""
        raise ProviderError("models.json 里没有可用的模型")
    if provider is not None:
        config = configs.get(provider)
        if config is None:
            raise ProviderError(f"没有名为 {provider} 的供应商")
        if not config.models:
            raise ProviderError(f"{provider} 没有模型")
        ids = [item.id for item in config.models]
        return provider, DEFAULT_MODEL if DEFAULT_MODEL in ids else ids[0]
    for provider_id in (DEFAULT_PROVIDER, *sorted(configs)):
        config = configs.get(provider_id)
        if config is not None and any(item.id == model for item in config.models):
            return config.id, cast(str, model)
    raise ProviderError(f"没有供应商提供模型 {model}")


def _print_options(args: _ShellArgs) -> PrintOptions:
    """print 子命令的参数转成一次打印输入."""
    return PrintOptions(
        agent=args.agent,
        provider=args.provider,
        model=args.model,
        prompt=args.prompt,
        thinking=args.thinking,
        session_path=args.session,
        session_backend=args.backend,
        cwd=args.cwd,
        system=args.system,
        approval=args.approval,
        approval_locked=args.approval_locked,
        sandbox=args.sandbox,
        extensions=tuple(args.extension),
        skills=_skills_option(args),
        timeout=args.timeout,
    )


def _repl_options(args: _ShellArgs) -> ReplOptions:
    """run 子命令的参数转成一次 REPL 输入."""
    return ReplOptions(
        agent=args.agent,
        approval_locked=args.approval_locked,
        provider=args.provider,
        model=args.model,
        session_path=args.session,
        session_backend=args.backend,
        continue_latest=args.continue_latest,
        new_session=args.new,
        thinking=args.thinking,
        cwd=args.cwd,
        system=args.system,
        approval=args.approval,
        sandbox=args.sandbox,
        extensions=tuple(args.extension),
        skills=_skills_option(args),
        timeout=args.timeout,
    )


def _serve_options(args: _ShellArgs) -> ServeOptions:
    return ServeOptions(
        agent=args.agent,
        provider=args.provider,
        model=args.model,
        session_path=args.session,
        session_backend=args.backend,
        continue_latest=args.continue_latest,
        new_session=args.new,
        thinking=args.thinking,
        cwd=args.cwd,
        system=args.system,
        approval=args.approval,
        sandbox=args.sandbox,
        extensions=tuple(args.extension),
        skills=_skills_option(args),
        timeout=args.timeout,
        approval_locked=args.approval_locked,
    )


def main(argv: list[str] | None = None) -> int:
    """解析参数并运行子命令, 返回退出码。"""
    # argparse 只返回 Namespace; 字段由 add_argument 的 default 与 type 保证,
    # 这里按子类收窄, 让后面的构造不再碰 Any.
    argv = sys.argv[1:] if argv is None else argv
    args = cast(_ShellArgs, build_parser().parse_args(argv or ["tui"]))
    if args.command in ("attach", "acp"):
        try:
            client = Client(args.url, args.workspace)
            if args.command == "acp":
                from .acp import run_acp

                return run_acp(client)
            from .tui import run_tui

            return run_tui(client)
        except ClientError as error:
            sys.stderr.write(f"{error}\n")
            return 2
    if args.command == "web":
        args.command = "serve"
    try:
        args.provider, args.model = resolve_model_selection(
            args.provider, args.model, allow_empty=args.command == "serve"
        )
    except ProviderError as error:
        if args.command != "im":
            sys.stderr.write(f"{error}\n")
            return 2
        args.provider = args.provider or ""
        args.model = args.model or ""
    with ExitStack() as stack:
        try:
            config = load_settings()
            event_bus_factory(config)
            args.approval_locked = args.approval_arg is not None
            args.approval = args.approval_arg or approval_mode(
                config.get("approval", DEFAULT_APPROVAL)
            )
            args.sandbox = bool(args.sandbox or config.get("sandbox", False))
            args.backend = session_backend(
                args.session_backend or config.get("session_backend", "jsonl"),
                args.sessions_dir or config.get("sessions_dir"),
                args.database or config.get("database"),
            )
            raw_cwd = Path.cwd() if args.command == "tui" else Path(args.cwd)
            args.cwd = str(raw_cwd.resolve())
            if args.command == "serve":
                args.format_name = args.format_name or config.get("format", DEFAULT_FORMAT)
                if args.format_name not in format_names():
                    raise ValueError("未知的 SSE 格式")
                args.events = event_relay(
                    args.relay or config.get("relay", "memory"),
                    args.redis_url or config.get("redis_url"),
                    args.redis_prefix or config.get("redis_prefix"),
                )
                if args.events is not None:
                    stack.callback(args.events.close)
            requested = args.agent
            use_mcp = not args.no_mcp and config.get("mcpServers") and args.approval != "read-only"

            def profile_for(cwd: str) -> AgentProfile:
                profile = resolve_profile(requested, cwd)
                if "tools" in config:
                    profile = configure_tools(profile, config["tools"])
                if use_mcp and profile.mcp:
                    servers = stack.enter_context(
                        McpServers(mcp_servers(config["mcpServers"]), cwd=cwd)
                    )
                    profile = replace(profile, tools=(*profile.tools, *servers.tools.values()))
                return profile

            if "tools" in config or use_mcp:
                args.agent = profile_for(args.cwd)
        except (ValueError, OSError, ImportError, McpError, ExceptionGroup) as error:
            sys.stderr.write(f"配置或连接失败: {error}\n")
            return 2
        if args.command == "run":
            return asyncio.run(run_repl(_repl_options(args)))
        if args.command == "tui":
            from .tui import run_tui

            # 独立终端不扫描历史来复用空会话, 也不与其他进程共用空草稿。
            args.new = args.session is None and not args.continue_latest
            return run_tui(_serve_options(args))
        if args.command == "serve":
            return run_web(
                replace(
                    _serve_options(args),
                    host=args.host,
                    port=args.port,
                    format_name=args.format_name,
                    relay=args.events,
                    workspace_profile=profile_for,
                )
            )
        if args.command == "im":
            from .im.entry import ImEntryOptions, run_im, run_im_list_chats, run_im_watch
            from .im.lark.errors import LarkApiError, LarkPlatformError

            options = ImEntryOptions(
                config_path=None if args.config is None else Path(args.config),
                provider=args.provider,
                model=args.model,
                agent=args.agent,
                cwd=args.cwd,
                system=args.system,
                approval=args.approval,
                approval_locked=args.approval_locked,
                sandbox=args.sandbox,
                extensions=tuple(args.extension),
                skills=_skills_option(args),
                thinking=args.thinking,
                timeout=args.timeout,
                session_backend=args.backend,
            )
            if args.list_chats or args.discover:
                from .im.discover import PERMISSION_HINT, describe_lark_error

                prefix = "监听消息失败" if args.discover else "列出群会话失败"
                try:
                    if args.discover:
                        return asyncio.run(run_im_watch(options))
                    return asyncio.run(run_im_list_chats(options))
                except KeyboardInterrupt:
                    return 0
                except (ValueError, OSError) as error:
                    sys.stderr.write(f"{prefix}: {error}\n")
                    return 2
                except (LarkApiError, LarkPlatformError) as error:
                    detail = describe_lark_error(error)
                    sys.stderr.write(f"{prefix}: {detail}\n{PERMISSION_HINT}\n")
                    return 2
            try:
                return asyncio.run(run_im(options))
            except KeyboardInterrupt:
                return 0
            except (ValueError, OSError) as error:
                sys.stderr.write(f"IM 启动失败: {error}\n")
                return 2
        return asyncio.run(run_print(_print_options(args)))


if __name__ == "__main__":
    raise SystemExit(main())
