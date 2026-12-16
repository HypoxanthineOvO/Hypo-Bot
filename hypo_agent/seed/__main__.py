import argparse
import sys
import httpx
from pydantic import ValidationError
from hypo_agent.schema import AgentError
from .client import execute
from .display import render
from .files import write_export


def common(parser, *, sub=False):
    defaults = {"config-dir":"config", "data-dir":"data", "seed-dir":None}
    for name, value in defaults.items():
        parser.add_argument("--" + name, default=argparse.SUPPRESS if sub else value)


def main(argv=None):
    parser = argparse.ArgumentParser(description="比较、补差导入和导出本人资料；从不删除库中条目")
    common(parser)
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("diff", "apply", "export"):
        command = commands.add_parser(action)
        common(command, sub=True)
        if action in ("diff", "apply"):
            mode = command.add_mutually_exclusive_group()
            mode.add_argument("--fill-only", action="store_true", help="只补判断资料；保留已经登记的字段")
            mode.add_argument("--interview-overrides", action="store_true", help="应用已确认的采访字段，保存旧版本")
            if action == "apply":
                mode.add_argument("--take-file", nargs="+", action="extend", default=[])
        if action == "export":
            command.add_argument("directory", help="空的输出目录，已有目录也必须为空")
    args = parser.parse_args(argv)
    try:
        result, mode = execute(args.action, args.config_dir, args.data_dir, args.seed_dir,
                               getattr(args, "take_file", []), fill_only=getattr(args, "fill_only", False),
                               interview_overrides=getattr(args, "interview_overrides", False))
        if args.action == "export":
            write_export(args.directory, result.tables)
            print(f"方式：{mode}\n已导出 {sum(len(rows) for rows in result.tables.values())} 条资料到 {args.directory}")
        else:
            print(render(result, mode))
    except AgentError as exc:
        print("未执行：" + exc.error.message, file=sys.stderr)
        return 1
    except (ValidationError, ValueError, OSError, httpx.HTTPError) as exc:
        # 不把 HTTP 请求中的令牌、错误输入的账号等原件回显到诊断。
        print(f"未执行：资料或连接不正确（{type(exc).__name__}），请检查路径、配置和字段", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
