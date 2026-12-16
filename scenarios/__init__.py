"""七个验收场景均为必过项；断言或基础设施失败返回非零。"""
from importlib import import_module
from pathlib import Path
import time
from .framework import Harness

CASES = ("project_progress", "booking_payments", "ideas", "unauthorized",
         "ask_roundtrip", "restart", "judge_unavailable")


def run(names=None, keep_data=None):
    selected = names or CASES
    results, failed = [], False
    for name in selected:
        case = import_module(f"scenarios.{name}.case")
        start = time.monotonic()
        status, note = "通过", ""
        try:
            with Harness(Path(__file__).parent / name, keep_data) as harness:
                case.run(harness)
            if case.PENDING:
                status, note = "待通过（意外通过）", "请负责人复核后取消待通过标记"
        except AssertionError as exc:
            status = "待通过" if case.PENDING else "失败"
            failed |= not case.PENDING
            note = str(exc)
        except Exception as exc:
            status, note, failed = "基础设施错误", f"{type(exc).__name__}: {exc}", True
        results.append((case.NAME, status, time.monotonic() - start, note))
    print("场景 | 结果 | 耗时 | 说明")
    print("--- | --- | --- | ---")
    for name, status, seconds, note in results:
        print(f"{name} | {status} | {seconds:.2f}s | {note}")
    if keep_data:
        print(f"保留数据：{Path(keep_data).resolve()}；用 --data-dir 指向此目录启动核心即可查看。")
    return 1 if failed else 0
