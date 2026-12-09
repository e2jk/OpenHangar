"""The app's own warnings and errors reach the container log (stderr).

They were dropped: the security alert handler on the "openhangar" logger
stops Python's last-resort output, and gunicorn configures only its own
loggers, so e.g. every failed background data check went unseen."""

import io
import logging
import logging.handlers

import init  # pyright: ignore[reportMissingImports]
import pytest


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


def _file_handlers():
    return [
        h for h in logging.getLogger().handlers if isinstance(h, init._FileLogHandler)
    ]


@pytest.fixture
def log_dir(tmp_path, monkeypatch):
    """LOG_DIR in a temporary folder, without the file handler of a test
    before, and none left behind."""
    root = logging.getLogger()

    def drop():
        for handler in _file_handlers():
            root.removeHandler(handler)
            handler.close()

    drop()
    monkeypatch.setattr(init, "LOG_DIR", tmp_path)
    yield tmp_path
    drop()


def test_with_a_mounted_logs_folder_they_go_to_a_rotating_file(log_dir):
    init._log_to_stderr()
    init._log_to_stderr()  # idempotent
    (handler,) = _file_handlers()
    assert handler.maxBytes == init.LOG_FILE_BYTES
    assert handler.backupCount == init.LOG_FILE_COUNT
    logging.getLogger("openhangar.data_checks").error("checks failed")
    logging.getLogger("openhangar.data_checks").info("not kept")
    handler.flush()
    text = (log_dir / "openhangar.log").read_text(encoding="utf-8")
    assert "ERROR openhangar.data_checks: checks failed" in text
    assert "not kept" not in text


def test_without_the_folder_or_unwritable_there_is_no_file(
    log_dir, monkeypatch, caplog
):
    monkeypatch.setattr(init, "LOG_DIR", log_dir / "missing")
    init._log_to_stderr()
    assert _file_handlers() == []

    def refuse(*_args, **_kwargs):
        raise PermissionError("read-only")

    monkeypatch.setattr(init, "LOG_DIR", log_dir)
    monkeypatch.setattr(init._FileLogHandler, "__init__", refuse)
    with caplog.at_level(logging.WARNING):
        init._log_to_stderr()
    assert _file_handlers() == []
    assert "Not writing the log file" in caplog.text


def test_a_file_access_log_is_rotated(tmp_path):
    import gunicorn_conf  # pyright: ignore[reportMissingImports]
    from gunicorn.config import Config

    cfg = Config()
    cfg.set("accesslog", str(tmp_path / "openhangar-access.log"))
    logger = gunicorn_conf.RedactingLogger(cfg)
    (handler,) = logger.access_log.handlers
    assert isinstance(handler, logging.handlers.RotatingFileHandler)
    assert handler.maxBytes == gunicorn_conf.ACCESS_LOG_BYTES
    handler.close()

    cfg.set("accesslog", "-")  # to stdout: left as gunicorn makes it
    logger = gunicorn_conf.RedactingLogger(cfg)
    (handler,) = logger.access_log.handlers
    assert type(handler) is logging.StreamHandler
