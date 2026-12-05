"""Log redaction: defense in depth against secrets reaching log output (ADR-033).

No code logs request headers or bodies (ADR-015, SECURITY.md); this filter catches what slips
through anyway: a provider key quoted in an upstream error, an httpx line with a URL, a
traceback holding a header value. It rewrites each record's message, its arguments and its
exception text, replacing:

- the gateway's own configured secrets (admin token, tenant hash salt, vector API key);
- provider key formats: ``sk-ant-...``, ``sk-...``, Google ``AIza...``;
- ``Bearer <token>`` and ``key=``/``api_key=``/``token=`` style parameters;
- ``x-api-key``/``x-goog-api-key``/``authorization`` header values.

A record with nothing to hide is left as it is. Otherwise the format string and each argument
are redacted separately, so formatters that read ``record.args`` (uvicorn's access log) still
work; only a secret split across them is handled by merging the message (ADR-040).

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

    def _arg(self, value: object) -> object:
        # Non-strings keep their type (uvicorn's access formatter needs an int status code)
        # unless their text holds something to hide.
        if isinstance(value, str):
            return redact(value, self.secrets)
        text = str(value)
        cleaned = redact(text, self.secrets)
        return value if cleaned == text else cleaned

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - a bad format string must not lose the record
            message = str(record.msg)
        cleaned = redact(message, self.secrets)
        if cleaned != message:
            self._scrub(record, cleaned)
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact(record.exc_text, self.secrets)
        if record.stack_info:
            record.stack_info = redact(record.stack_info, self.secrets)
        return True

    def _scrub(self, record: logging.LogRecord, cleaned: str) -> None:
        """Redact the message, keeping msg and args apart where that hides everything.

        Formatters such as uvicorn's access log read ``record.args`` themselves, so merging the
        arguments into ``msg`` and clearing ``args`` breaks them. Redact the format string and
        each argument instead; only when a secret spans them (``"key=%s"``) fall back to the
        merged, redacted message.
        """
        msg, args = record.msg, record.args
        try:
            if isinstance(args, tuple):
                new_args: object = tuple(self._arg(a) for a in args)
            elif isinstance(args, dict):
                new_args = {k: self._arg(v) for k, v in args.items()}
            else:
                new_args = args
            new_msg = redact(msg, self.secrets) if isinstance(msg, str) else msg
            record.msg, record.args = new_msg, new_args  # type: ignore[assignment]
            merged: str | None = record.getMessage()
        except Exception:  # noqa: BLE001 - use the merged message below
            merged = None
        if merged is not None and redact(merged, self.secrets) == merged:
            return
        record.msg = cleaned
        record.args = None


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
