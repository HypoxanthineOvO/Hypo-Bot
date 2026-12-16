"""Keep HTTP request traces quiet and redact secrets in any URL that is logged."""
import logging
import re

_SECRET_QUERY = re.compile(r'([?&](?:token|access_token|api_key|key|secret)=)[^\s&#\'\"\)]+', re.I)


class RedactQuery(logging.Filter):
    def filter(self, record):
        message = record.getMessage()
        redacted = _SECRET_QUERY.sub(r'\1[REDACTED]', message)
        if redacted != message:
            record.msg, record.args = redacted, ()
        return True


_FILTER = RedactQuery()


def protect_http_logs():
    for name in ('httpx', 'httpcore'):
        logger = logging.getLogger(name)
        if logger.level < logging.WARNING:
            logger.setLevel(logging.WARNING)
        logger.addFilter(_FILTER)
