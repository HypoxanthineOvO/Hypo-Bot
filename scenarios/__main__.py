import argparse
from . import CASES, run


def main():
    parser = argparse.ArgumentParser(description="用隔离的核心与模拟渠道运行七个场景")
    parser.add_argument("names", nargs="*", help="场景英文名，留空则全部运行")
    parser.add_argument("--name", action="append", choices=CASES)
    parser.add_argument("--keep-data", help="所有选中场景使用同一个保留目录")
    args = parser.parse_args()
    unknown = set(args.names) - set(CASES)
    if unknown:
        parser.error("未知场景：" + ", ".join(sorted(unknown)))
    raise SystemExit(run(args.name or args.names, args.keep_data))


if __name__ == "__main__":
    main()
