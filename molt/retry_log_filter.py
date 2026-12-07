"""Strip the query string from every URL urllib3 logs when it retries a request.

The loggers are process-wide, so this one filter covers every provider's signed URLs.
Importing the module installs it once; each service imports it so a run that loads only that service is covered.
"""

import logging
import re

FILTER_NAME = "retry-log-query"
TRANSPORT_LOGGER_NAMES = ("urllib3.connectionpool", "urllib3.util.retry")
# urllib3 passes the request URL as its own log argument and requests leaves ' ( ) " unescaped in it,
# so string arguments are cut at their first "?" before the pattern runs on the formatted message.
# shortcut: a URL inside exception text still ends at ' ( ) ", so a signed value holding one is cut early;
# tighten it if a provider does this.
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


for _logger_name in TRANSPORT_LOGGER_NAMES:
    _transport_log = logging.getLogger(_logger_name)
    if not any(filter_.name == FILTER_NAME for filter_ in _transport_log.filters):
        _transport_log.addFilter(QueryStripFilter(FILTER_NAME))
