"""Strip query strings from urllib3 retry logs so signed URLs/tokens are never logged (`CORE-04`)."""

from __future__ import annotations

import logging
import re

FILTER_NAME = "retry-log-query"
TRANSPORT_LOGGER_NAMES = ("urllib3.connectionpool", "urllib3.util.retry")
_QUERY = re.compile(r"\?[^\s()'\"]*")


class QueryStripFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(arg.split("?", 1)[0] if isinstance(arg, str) else arg for arg in record.args)
        message = record.getMessage()
        stripped = _QUERY.sub("", message)
        if stripped != message:
            record.msg, record.args = stripped, ()
        return True


def install_retry_log_filter() -> None:
    for logger_name in TRANSPORT_LOGGER_NAMES:
        log = logging.getLogger(logger_name)
        if not any(f.name == FILTER_NAME for f in log.filters):
            log.addFilter(QueryStripFilter(FILTER_NAME))


install_retry_log_filter()
