"""Run isolated, reviewable L2 dialogue regression scenarios."""
import asyncio
from pathlib import Path
import sys

from hypo_agent.config.loader import resource
from hypo_agent.logging_setup import redact_log_text
from hypo_agent.schema import AgentError

from hypo_agent.egress import EgressSealError


def configure_parser(parser):
    sub = parser.add_subparsers(dest="eval_command", required=True)
    suggest = sub.add_parser("suggest", help="根据 Git 变更推荐回归标签")
    scope = suggest.add_mutually_exclusive_group()
    scope.add_argument("--base", help="基准引用，默认 main 或 HEAD")
    scope.add_argument("--staged", action="store_true", help="仅查看暂存区")
    run = sub.add_parser("run", help="在本机封闭环境运行拟真场景")
    run.add_argument("--profile", required=True, type=Path)
    run.add_argument("--out", required=True, type=Path)
    run.add_argument("--tags", default="", help="逗号并集，加号交集")
    run.add_argument("--baseline", type=Path, help="上一轮 run.json")
    run.add_argument("--bindings", type=Path, help="场景别名映射 YAML")
    run.add_argument("--backend", choices=("real", "fake"), default="real")
    run.add_argument("--allow-agy-acp", action="store_true",
                     help="允许保留 pi_agy_binary 仅供 models.* 中的 agy-acp/ 对话模型使用")
    run.add_argument("--scenarios", type=Path, default=resource("eval/l2/scenarios", "eval/l2/scenarios"))


def run_command(args):
    try:
        if args.eval_command == "suggest":
            from .suggest import suggest
            return suggest(args)
        from .runner import run_eval
        return asyncio.run(run_eval(args))
    except EgressSealError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except AgentError as exc:
        print(redact_log_text(exc.error.message), file=sys.stderr)
        return 1
    except (RuntimeError, ValueError) as exc:
        print(redact_log_text(str(exc)), file=sys.stderr)
        return 1
