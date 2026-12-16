import argparse
import logging
import uvicorn
from hypo_agent.config import ConfigLoadError
from hypo_agent.config.runtime import LoggingConfig
from hypo_agent.logging_setup import redact_log_text, setup_logging
from hypo_agent.timezones import use_runtime_timezone
from hypo_agent.brand import APP_NAME, CLI_NAME
from hypo_agent.core import create_app
from hypo_agent.core.server import CoreServer
from hypo_agent.schema import AgentError


log = logging.getLogger(__name__)


def main():
    parser = argparse.ArgumentParser(prog=CLI_NAME, description=f"启动 {APP_NAME} 核心")
    parser.add_argument("--config-dir", default="config")
    parser.add_argument("--data-dir", default="data")
    parser.add_argument("--port", type=int)
    args = parser.parse_args()
    try:
        app = create_app(args.config_dir, args.data_dir)
    except Exception as exc:
        setup_logging(args.data_dir, LoggingConfig())
        if isinstance(exc, (ConfigLoadError, AgentError)):
            log.error("核心启动失败 %s", exc)
        else:
            log.exception("核心启动失败")
        message = redact_log_text(exc.error.message) if isinstance(exc, AgentError) else "请查看系统日志"
        parser.exit(1, f"核心启动失败：{message}\n")
    ctx = app.state.ctx
    runtime = ctx.config.current.runtime
    use_runtime_timezone(runtime.timezone)
    setup_logging(args.data_dir, runtime.logging, timezone=runtime.timezone)
    log.info("核心启动已加载配置 version=%s backend=%s timezone=%s",
             ctx.config.version, runtime.backend, runtime.timezone)
    config = uvicorn.Config(app, host=runtime.host, port=args.port or runtime.port,
                            timeout_graceful_shutdown=2, log_config=None)
    CoreServer(config, app.state.ctx.shutdown_requested).run()


if __name__ == "__main__":
    main()
