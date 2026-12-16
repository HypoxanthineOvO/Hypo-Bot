#!/usr/bin/env python3
"""Safe migration helper: copy legacy Hypo-Agent data into a Hypo-Bot profile (dry-run by default)."""
from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path


def check_sqlite(db_path: Path, *, full: bool = False) -> tuple[bool, str]:
    if not db_path.exists():
        return False, f"数据库不存在: {db_path}"
    try:
        conn = sqlite3.connect(f"{db_path.absolute().as_uri()}?mode=ro", uri=True)
        try:
            row = conn.execute("PRAGMA integrity_check" if full else "PRAGMA quick_check").fetchone()
            ok = bool(row and row[0] == "ok")
            message = str(row[0] if row else "unknown")
            if full and ok:
                version, = conn.execute("PRAGMA user_version").fetchone()
                message = f"{message}, user_version={version}"
            return ok, message
        finally:
            conn.close()
    except Exception as exc:
        return False, str(exc)


def snapshot_directory(legacy_dir: Path) -> tempfile.TemporaryDirectory:
    # tempfile.gettempdir() can test writability by creating a file in TMPDIR.
    candidates = [os.getenv(name) for name in ("TMPDIR", "TEMP", "TMP")]
    for candidate in filter(None, [*candidates, "/tmp", "/var/tmp", "/usr/tmp"]):
        directory = Path(candidate).resolve()
        if directory.is_relative_to(legacy_dir):
            continue
        try:
            return tempfile.TemporaryDirectory(dir=directory)
        except OSError:
            continue
    raise OSError("无法在源目录之外创建临时目录")


def check_dry_run(db_path: Path) -> tuple[bool, str]:
    if not db_path.is_file():
        return False, f"数据库不存在: {db_path}"
    try:
        with snapshot_directory(db_path.parent.resolve()) as directory:
            snapshot = Path(directory) / db_path.name
            shutil.copyfile(db_path, snapshot)
            for suffix in ("-wal", "-shm"):
                source = db_path.with_name(db_path.name + suffix)
                if source.is_file():
                    shutil.copyfile(source, snapshot.with_name(snapshot.name + suffix))
            return check_sqlite(snapshot, full=True)
    except OSError as exc:
        return False, str(exc)


def backup_sqlite(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    src_conn = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    dst_conn = sqlite3.connect(str(dst))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="原地无缝迁移辅助脚本：把旧版数据安全备份并迁入新的 Hypo-Bot 配置包（默认 dry-run 只检查不改动）。"
    )
    parser.add_argument("--legacy-data-dir", type=Path, required=True, help="旧版运行数据目录（含 core.db 与 files/）")
    parser.add_argument("--target-profile", type=Path, required=True, help="新的 Hypo-Bot 外部配置包目录")
    parser.add_argument("--backup-dir", type=Path, default=None, help="迁移前备份目录（默认在目标配置包旁生成时间戳备份）")
    parser.add_argument("--execute", action="store_true", help="真正执行数据库一致性备份与文件复制（默认仅预演）")
    args = parser.parse_args()

    legacy_dir = args.legacy_data_dir.expanduser().resolve()
    target_profile = args.target_profile.expanduser().resolve()
    target_data = target_profile / "data"
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_dir = (args.backup_dir or (target_profile.parent / f"cutover-backup-{ts}")).expanduser().resolve()

    legacy_db = legacy_dir / "core.db"
    ok, msg = check_sqlite(legacy_db) if args.execute else check_dry_run(legacy_db)
    print(f"[预检] 旧库 {legacy_db}: {'OK' if ok else 'FAIL'} ({msg})")
    if not ok:
        return 1

    if not target_profile.exists():
        print(f"[预检] 目标配置包目录不存在: {target_profile}")
        return 1

    legacy_files = legacy_dir / "files"
    print(f"[预检] 旧附件目录: {legacy_files} ({'存在' if legacy_files.exists() else '不存在，将跳过'})")
    print(f"[预检] 目标数据目录: {target_data}")
    print(f"[预检] 安全备份目录: {backup_dir}")

    if not args.execute:
        print("\n[演习模式] 未修改任何文件。确认旧服务已停机后，加 --execute 执行正式迁移：")
        print(f"  python3 {Path(__file__).name} --legacy-data-dir {legacy_dir} --target-profile {target_profile} --execute")
        return 0

    print("\n[执行 1/3] 正在使用 SQLite 在线一致性 API 备份旧库到安全备份目录...")
    backup_sqlite(legacy_db, backup_dir / "core.db")
    if target_data.exists() and (target_data / "core.db").exists():
        backup_sqlite(target_data / "core.db", backup_dir / "previous_target_core.db")

    print("[执行 2/3] 正在写入目标配置包数据目录...")
    backup_sqlite(backup_dir / "core.db", target_data / "core.db")
    if legacy_files.exists():
        shutil.copytree(legacy_files, target_data / "files", dirs_exist_ok=True)

    print("[执行 3/3] 正在校验迁入后的数据库完整性...")
    ok2, msg2 = check_sqlite(target_data / "core.db")
    print(f"[校验] 新库 {target_data / 'core.db'}: {'OK' if ok2 else 'FAIL'} ({msg2})")
    if not ok2:
        print(f"[回滚提示] 请从 {backup_dir} 恢复。")
        return 2

    print("\n迁移完成！接下来请运行：")
    print(f"  uv run hypo-bot doctor --profile {target_profile}")
    print(f"  uv run hypo-bot up --profile {target_profile}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
