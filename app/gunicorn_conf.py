"""Gunicorn configuration.

Installs an access logger that masks secret tokens in the request line/path so
they are never written to the access log in clear text (security finding N-25),
and that rotates a file access log (/data/logs/openhangar-access.log) instead
of letting it grow without end.
The redaction logic lives in :mod:`log_redaction` (unit-tested); this file is
only the gunicorn glue and is excluded from coverage.
"""

import logging
import logging.handlers
import os
import sys
from typing import Any

# Ensure sibling modules (``log_redaction``, ``wsgi``) are importable when
# gunicorn execs this config file, regardless of the launch directory.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from gunicorn.glogging import Logger
from log_redaction import redact_sensitive_path

# A file access log is rotated at this size, keeping this many old files.
ACCESS_LOG_BYTES = 10 * 1024 * 1024
ACCESS_LOG_COUNT = 5


class RedactingLogger(Logger):  # type: ignore[misc]  # gunicorn ships no stubs
    """Access logger that masks secret tokens in the request path/line."""

    def atoms(
        self,
        resp: Any,
        req: Any,
        environ: dict[str, Any],
        request_time: Any,
    ) -> dict[str, Any]:
        atoms: dict[str, Any] = super().atoms(resp, req, environ, request_time)
        path = environ.get("PATH_INFO", "") or ""
        redacted = redact_sensitive_path(path)
        if redacted != path:
            atoms["U"] = redacted
            # The raw path appears verbatim inside the request-line atom ("r");
            # replace just that occurrence so the method/protocol stay intact.
            if atoms.get("r"):
                atoms["r"] = atoms["r"].replace(path, redacted, 1)
        return atoms

    def _set_handler(
        self, log: logging.Logger, output: Any, fmt: Any, stream: Any = None
    ) -> None:
        """gunicorn's own handler, a rotating one in place of a plain file."""
        super()._set_handler(log, output, fmt, stream)
        handler = self._get_gunicorn_handler(log)
        if type(handler) is not logging.FileHandler:
            return  # stdout, or nothing
        rotating = logging.handlers.RotatingFileHandler(
            handler.baseFilename,
            maxBytes=ACCESS_LOG_BYTES,
            backupCount=ACCESS_LOG_COUNT,
        )
        rotating.setFormatter(fmt)
        rotating._gunicorn = True  # type: ignore[attr-defined]  # gunicorn's marker
        log.removeHandler(handler)
        handler.close()
        log.addHandler(rotating)


logger_class = RedactingLogger
