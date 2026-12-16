"""Create, inspect and run a local Hypo-Bot profile."""
import argparse
import gzip
import io
import os
from pathlib import Path
import secrets
import sys
import tarfile
import tempfile

import httpx
import yaml

from .brand import APP_NAME, CLI_NAME, CONFIG_FILENAME, LEGACY_CONFIG_FILENAME
from .config import ConfigLoadError, load
from .config.loader import resource
from .core.web import dist_directory
from .logging_setup import redact_log_text
from .stack import Stack, StackError, alive, probe
from .stack_config import check_setup, plan

TEMPLATES = ("grad-student", "undergrad", "office-worker")


def with_console_token(content):
    settings = yaml.safe_load(content)
    runtime = settings.setdefault("runtime", {})
    token = runtime.get("console_token")
    if token == "${HYPO_CONSOLE_TOKEN:-}":
        # Keep template comments and the environment override.
        default = secrets.token_urlsafe(24)
        return content.replace(token.encode(), f"${{HYPO_CONSOLE_TOKEN:-{default}}}".encode())
    if not token or not token.strip():
        runtime["console_token"] = secrets.token_urlsafe(24)
        return yaml.safe_dump(settings, allow_unicode=True, sort_keys=False).encode()
    return content


def init_profile(directory, template, force):
    source = resource("templates", "templates") / template
    if not source.is_dir():
        raise StackError("找不到内置身份模板")
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise StackError("请给出可写入的配置目录")
    if directory.exists() and not force:
        raise StackError("配置目录已存在。请换一个目录，或用 --force 更新模板文件")
    files = sorted(path for path in source.rglob("*") if path.is_file())
    targets = [(path, directory / (CONFIG_FILENAME if path.relative_to(source) == Path(LEGACY_CONFIG_FILENAME)
                                   else path.relative_to(source))) for path in files]
    for _, target in targets:
        if target.is_symlink() or (target.exists() and not target.is_file()) or any(
            parent.is_symlink() or (parent.exists() and not parent.is_dir())
            for parent in target.parents if parent.is_relative_to(directory)
        ):
            raise StackError("模板路径与现有文件或符号链接冲突")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    for path, target in targets:
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".template-", dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as output:
                content = path.read_bytes()
                if target == directory / CONFIG_FILENAME:
                    content = with_console_token(content)
                output.write(content)
            if force:
                os.replace(temporary, target)
            else:
                os.link(temporary, target)
        finally:
            Path(temporary).unlink(missing_ok=True)
    print(f"已创建 {template} 配置包 · {directory}")


def managed_ports(state):
    return {(process.name, process.port) for process in state.processes if alive(process)}


def render_checks(checks):
    return "\n".join(f"[{check.level}] {redact_log_text(check.message)}" for check in checks)


def status(stack, state, services):
    if not state.processes:
        print("当前没有托管进程")
        return 0
    by_name = {service.name: service for service in services}
    unhealthy = False
    with httpx.Client(timeout=.7, trust_env=False) as client:
        for process in state.processes:
            running = alive(process)
            result = "未探测"
            if running:
                service = by_name.get(process.name)
                if process.name == "core":
                    values = [probe(client, process)]
                elif service is not None and service.port == process.port:
                    values = [probe(client, process, channel) for channel in service.channels]
                else:
                    values = []
                if values:
                    result = f"{sum(value is True for value in values)}/{len(values)} 健康"
                unhealthy |= not values or not all(value is True for value in values)
            else:
                unhealthy = True
            print(f"{process.name:<7} PID {process.pid:<8} 端口 {process.port:<5} "
                  f"{'运行中' if running else '已退出'} · {result}")
    return int(unhealthy)


def log_paths(directory):
    return sorted(path for path in directory.glob("*.log*") if path.is_file() and not path.is_symlink())


def secrets_from(snapshot):
    if snapshot is None:
        return ()
    values = {snapshot.runtime.console_token, *(channel.token for channel in snapshot.channels.channels)}
    return sorted((value for value in values if value), key=len, reverse=True)


def sanitized_lines(path, tokens):
    read = gzip.open if path.suffix == ".gz" else open
    with read(path, "rt", encoding="utf-8", errors="replace") as input_file:
        for line in input_file:
            for token in tokens:
                line = line.replace(token, "[REDACTED]")
            yield redact_log_text(line)


def add_bytes(archive, name, content):
    info = tarfile.TarInfo(name)
    info.size = len(content)
    info.mode = 0o600
    archive.addfile(info, io.BytesIO(content))


def show_logs(stack, state, args):
    from collections import deque

    files = log_paths(stack.logs)
    if args.bundle is not None:
        snapshot, _, checks = check_setup(stack.profile, stack.data, managed=managed_ports(state), probe_sources=False)
        tokens = secrets_from(snapshot)
        output = Path(args.bundle).expanduser()
        fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream, tarfile.open(fileobj=stream, mode="w:gz") as archive:
                add_bytes(archive, "doctor.txt", (render_checks(checks) + "\n").encode())
                for path in files:
                    # Spool large redacted logs to temporary storage before writing their tar header.
                    with tempfile.TemporaryFile() as redacted:
                        for line in sanitized_lines(path, tokens):
                            redacted.write(line.encode())
                        info = tarfile.TarInfo(f"logs/{path.name.removesuffix('.gz')}")
                        info.size, info.mode = redacted.tell(), 0o600
                        redacted.seek(0)
                        archive.addfile(info, redacted)
        except BaseException:
            output.unlink(missing_ok=True)
            raise
        print(f"已生成日志包 · {output}")
        return 0

    try:
        tokens = secrets_from(load(stack.profile))
    except ConfigLoadError:
        tokens = ()
    current = [path for path in files if path.suffix == ".log"]
    for path in current:
        print(f"--- {path.name} ---")
        print("".join(deque(sanitized_lines(path, tokens), maxlen=args.tail)), end="")
    if not current:
        print("当前没有进程日志")
    return 0


def build_parser():
    parser = argparse.ArgumentParser(prog=CLI_NAME, description=f"配置和运行 {APP_NAME}")
    subcommands = parser.add_subparsers(dest="command", required=True)
    summaries = {"init": "创建外部配置包", "doctor": "检查配置和启动条件", "up": "启动本机服务",
                 "status": "查看托管进程和健康状态", "down": "停止托管服务", "logs": "查看或打包日志"}
    for command, summary in summaries.items():
        sub = subcommands.add_parser(command, help=summary)
        sub.add_argument("--profile", type=Path, required=True, help="外部配置包目录")
        if command != "init":
            sub.add_argument("--data-dir", type=Path, help="数据目录，默认使用配置包下的 data")
        if command == "init":
            sub.add_argument("--template", choices=TEMPLATES, default=TEMPLATES[0])
            sub.add_argument("--force", action="store_true", help="覆盖同名模板文件")
        elif command == "logs":
            sub.add_argument("--tail", type=int, default=100, help="每份当前日志显示的行数")
            sub.add_argument("--bundle", type=Path, help="创建 tar.gz 日志包")
    from .eval import configure_parser
    configure_parser(subcommands.add_parser("eval", help="运行拟真回归或分析变更影响"))
    return parser


def run(args):
    if args.command == "eval":
        from .eval import run_command
        return run_command(args)
    if args.command == "init":
        init_profile(args.profile.expanduser().absolute(), args.template, args.force)
        return 0
    profile = args.profile.expanduser().resolve()
    data = (args.data_dir or profile / "data").expanduser().resolve()
    stack = Stack(profile, data)
    if args.command == "down":
        with stack.lock():
            state = stack.read()
            if not state.processes:
                print("当前没有托管进程")
                return 0
            stack.stop(state)
        print("托管服务已停止")
        return 0
    if args.command == "up":
        with stack.lock():
            state = stack.read()
            if managed_ports(state):
                raise StackError("该配置已有托管进程。请用 status 查看，或先执行 down")
            snapshot, services, checks = check_setup(profile, data)
            print(render_checks(checks))
            if any(check.level == "FAIL" for check in checks):
                return 1
            stack.start(state, services)
            print(f"Core · {state.processes[0].url}/health")
            if dist_directory(snapshot.runtime):
                print(f"控制台 · {state.processes[0].url}/")
            if status(stack, state, services):
                print("[FAIL] 部分服务未通过健康检查，进程已保留。请用 status 复查或用 logs 查看原因。", file=sys.stderr)
                return 1
        return 0

    state = stack.read()
    if args.command == "doctor":
        _, _, checks = check_setup(profile, data, managed=managed_ports(state))
        print(render_checks(checks))
        return int(any(check.level == "FAIL" for check in checks))
    if args.command == "logs":
        return show_logs(stack, state, args)
    try:
        snapshot = load(profile)
        with httpx.Client(trust_env=False) as client:
            services = plan(snapshot, profile, data, client, [], False)
    except ConfigLoadError:
        services = []
    return status(stack, state, services)


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "logs" and args.tail < 0:
        parser.error("--tail 必须为非负整数")
    try:
        return run(args)
    except (StackError, ConfigLoadError) as exc:
        parser.exit(1, f"{APP_NAME}：{redact_log_text(str(exc))}\n")
    except OSError as exc:
        parser.exit(1, f"{APP_NAME}：文件或进程操作失败（{exc.strerror or type(exc).__name__}）\n")
    except KeyboardInterrupt:
        parser.exit(130, "\n操作已取消\n")


if __name__ == "__main__":
    raise SystemExit(main())
