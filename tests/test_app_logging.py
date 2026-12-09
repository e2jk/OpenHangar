"""The app's own warnings and errors reach the container log (stderr).

They were dropped: the security alert handler on the "openhangar" logger
stops Python's last-resort output, and gunicorn configures only its own
loggers, so e.g. every failed background data check went unseen."""

import io
import logging

import init  # pyright: ignore[reportMissingImports]


def _stderr_handlers():
    return [
        h for h in logging.getLogger().handlers if isinstance(h, init._StderrLogHandler)
    ]


def test_warnings_and_errors_of_app_loggers_reach_stderr(app):
    init.create_app()  # a second app: still one handler
    (handler,) = _stderr_handlers()
    stream = io.StringIO()
    old = handler.setStream(stream)
    try:
        logging.getLogger("openhangar.data_checks").error("checks failed")
        logging.getLogger("services.logbook_reader").warning("reader unreachable")
        logging.getLogger("openhangar.data_checks").info("not shown")
    finally:
        handler.setStream(old)
    out = stream.getvalue()
    assert "ERROR openhangar.data_checks: checks failed" in out
    assert "WARNING services.logbook_reader: reader unreachable" in out
    assert "not shown" not in out
