"""Run this local HTTP adapter on a same-user private Unix socket only."""
import argparse
import fcntl
import os
import stat
from pathlib import Path

import uvicorn
import yaml
from pydantic import ValidationError

from .config import load
from .service import make_app


def private_dir(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return path.is_absolute() and stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--socket", type=Path, required=True)
    parser.add_argument("--state-dir", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    if not private_dir(args.socket.parent) or not private_dir(args.state_dir):
        parser.error("需要本用户拥有的绝对路径私有目录（0700），用于套接字和调用记录")
    if args.socket.exists() or args.socket.is_symlink():
        parser.error("套接字路径已存在；请先确认适配器或上次退出状态")
    db_path = args.state_dir / "calls.sqlite3"
    if db_path.is_symlink():
        parser.error("调用记录不能是符号链接")
    try:
        settings = load(args.config)
    except (OSError, ValidationError, yaml.YAMLError):
        parser.error("只读适配器配置无法读取或无效")
    with (args.state_dir / "adapter.lock").open("a") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("调用记录目录已被另一只读适配器占用")
        uvicorn.run(make_app(settings, db_path), uds=str(args.socket), workers=1, access_log=False)


if __name__ == "__main__":
    main()
