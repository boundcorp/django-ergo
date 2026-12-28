"""Keep sensitive callback and bridge parameters out of Uvicorn's access log."""

import logging
from urllib.parse import unquote

_STRIP_QUERY_PATHS = ("/oauth/google/callback/",)
_STRIP_QUERY_PREFIXES = ("/api/studio-render-bridge/", "/vault/")


class OAuthCallbackQueryFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # Uvicorn's access formatter unpacks these five arguments itself, so
        # sanitize the target argument rather than rendering record.msg early.
        if isinstance(record.args, tuple) and len(record.args) == 5:
            client, method, target, version, status = record.args
            if isinstance(target, str):
                path, separator, _query = target.partition("?")
                decoded = unquote(path)
                if separator and (
                    decoded in _STRIP_QUERY_PATHS or any(decoded.startswith(p) for p in _STRIP_QUERY_PREFIXES)
                ):
                    record.args = (client, method, path, version, status)
        return True


def install_access_log_filter() -> None:
    logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(item, OAuthCallbackQueryFilter) for item in logger.filters):
        logger.addFilter(OAuthCallbackQueryFilter())
