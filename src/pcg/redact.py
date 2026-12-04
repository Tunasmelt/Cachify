"""Log redaction: defense in depth against secrets reaching log output (ADR-033).

No code logs request headers or bodies (ADR-015, SECURITY.md); this filter catches what slips
through anyway: a provider key quoted in an upstream error, an httpx line with a URL, a
traceback holding a header value. It rewrites each record's final message (arguments merged)
and its exception text, replacing:

- the gateway's own configured secrets (admin token, tenant hash salt, vector API key);
- provider key formats: ``sk-ant-...``, ``sk-...``, Google ``AIza...``;
- ``Bearer <token>`` and ``key=``/``api_key=``/``token=`` style parameters;
- ``x-api-key``/``x-goog-api-key``/``authorization`` header values.

A logger's filters apply only to records logged on that logger itself, not its children, so
``install`` adds the filter to every logger named under the given prefixes that exists now
(all ``pcg`` modules are imported before the app is created) and to the named roots.
"""

import logging
import re
from collections.abc import Iterable

REDACTED = "[REDACTED]"

_PATTERNS = (
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{16,}"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}"),
    re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=\-]{8,}"),
    re.compile(
        r"(?i)((?:x-api-key|x-goog-api-key|authorization|api[_-]?key|access[_-]?token|token|key)"
        r"[\"']?\s*[:=]\s*[\"']?)[^\s\"'&,;}]{6,}"
    ),
)

# Loggers that can carry upstream URLs, errors or tracebacks.
DEFAULT_LOGGERS = ("pcg", "uvicorn", "uvicorn.error", "uvicorn.access", "httpx", "httpcore")


def redact(text: str, secrets: Iterable[str] = ()) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, REDACTED)
    for pattern in _PATTERNS:
        text = pattern.sub(
            lambda m: (m.group(1) if m.re.groups else "") + REDACTED,
            text,
        )
    return text


class RedactingFilter(logging.Filter):
    """Rewrites a record's message and exception text; never drops a record."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        # Only secrets long enough not to match ordinary words.
        self.secrets = tuple(sorted({s for s in secrets if len(s) >= 8}, key=len, reverse=True))

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - a bad format string must not lose the record
            message = str(record.msg)
        record.msg = redact(message, self.secrets)
        record.args = None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact(record.exc_text, self.secrets)
        if record.stack_info:
            record.stack_info = redact(record.stack_info, self.secrets)
        return True


def install(secrets: Iterable[str] = (), roots: Iterable[str] = DEFAULT_LOGGERS) -> None:
    """Attach one filter (replacing any earlier one) to the roots and their existing children."""
    flt = RedactingFilter(secrets)
    names = set(roots)
    prefixes = tuple(f"{root}." for root in roots)
    names.update(n for n in logging.root.manager.loggerDict if n.startswith(prefixes))
    for name in names:
        logger = logging.getLogger(name)
        for old in [f for f in logger.filters if isinstance(f, RedactingFilter)]:
            logger.removeFilter(old)
        logger.addFilter(flt)


__all__ = ["DEFAULT_LOGGERS", "REDACTED", "RedactingFilter", "install", "redact"]
