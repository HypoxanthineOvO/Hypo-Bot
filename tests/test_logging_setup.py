import gzip
import logging

import pytest

from hypo_agent.config.runtime import LoggingConfig
from hypo_agent.logging_setup import setup_logging


@pytest.fixture
def restore_logging():
    root = logging.getLogger()
    level = root.level
    handlers = set(root.handlers)
    yield
    for handler in set(root.handlers) - handlers:
        root.removeHandler(handler)
        handler.close()
    root.setLevel(level)


@pytest.mark.parametrize("compress", [False, True])
def test_rotation_is_bounded_and_logs_are_redacted(tmp_path, restore_logging, compress):
    directory = setup_logging(tmp_path, LoggingConfig(max_bytes=480, backup_count=2, compress=compress))
    log = logging.getLogger("test.logs")
    for _ in range(30):
        log.info("轮转 %s", "字" * 400)
    log.info("core only")
    try:
        raise ValueError("password='synthetic error marker'")
    except ValueError:
        log.exception("Bearer unit.fixture api_key=%s secret: %s token=xy",
                      "sample-credential", "sample-secret")
    assert directory == tmp_path / "logs"
    assert (directory / "core.log").stat().st_mode & 0o777 == 0o600
    errors = (directory / "errors.log").read_text()
    assert "Traceback (most recent call last)" in errors and "ValueError" in errors
    assert "core only" not in errors
    for name in ("unit.fixture", "sample-credential", "sample-secret", "token=xy", "synthetic error marker"):
        assert name not in errors
    assert errors.count("[REDACTED]") >= 5
    files = sorted(directory.glob("core.log*"))
    assert len(files) == 3
    for path in files:
        data = gzip.decompress(path.read_bytes()) if path.suffix == ".gz" else path.read_bytes()
        assert len(data) <= 480


def test_zero_backups_replaces_active_file_and_directory_is_configurable(tmp_path, restore_logging):
    directory = setup_logging(tmp_path, LoggingConfig(directory="diagnostics", max_bytes=120, backup_count=0))
    log = logging.getLogger("test.logs")
    log.info("first record %s", "字" * 100)
    log.info("second record %s", "字" * 100)
    assert set(path.name for path in directory.iterdir()) == {"core.log", "errors.log"}
    content = (directory / "core.log").read_bytes()
    assert len(content) <= 120 and b"first record" not in content and b"second record" in content
