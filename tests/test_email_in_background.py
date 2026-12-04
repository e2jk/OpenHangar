"""Notification e-mails sent while answering a request go out from a
background thread, and a notification's e-mails share one SMTP
connection (#680)."""

import smtplib
from unittest.mock import MagicMock, patch

import pytest  # pyright: ignore[reportMissingImports]
from services import email_service  # pyright: ignore[reportMissingImports]
from services import notification_service as ns  # pyright: ignore[reportMissingImports]


@pytest.fixture
def smtp(monkeypatch):
    monkeypatch.setenv("OPENHANGAR_SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("OPENHANGAR_SMTP_FROM_ADDRESS", "no-reply@example.com")
    monkeypatch.setenv("OPENHANGAR_SMTP_USE_TLS", "false")
    monkeypatch.setenv("OPENHANGAR_SMTP_USER", "user")
    monkeypatch.setenv("OPENHANGAR_SMTP_PASSWORD", "secret")
    monkeypatch.delenv("OPENHANGAR_ENV", raising=False)
    mock = MagicMock()
    with patch.object(email_service.smtplib, "SMTP", mock):
        yield mock


def test_a_batch_sends_over_one_connection(smtp):
    with email_service.smtp_batch():
        email_service.send_email("a@example.com", "Hello", "Body")
        with email_service.smtp_batch():  # nested: the same batch
            email_service.send_email("b@example.com", "Hello", "Body")
        smtp.return_value.quit.assert_not_called()
    smtp.assert_called_once()
    smtp.return_value.login.assert_called_once_with("user", "secret")
    assert smtp.return_value.sendmail.call_count == 2
    smtp.return_value.quit.assert_called_once()


def test_a_failed_send_drops_the_connection(smtp):
    first, second = MagicMock(), MagicMock()
    first.sendmail.side_effect = smtplib.SMTPServerDisconnected("gone")
    first.close.side_effect = OSError("already closed")
    smtp.side_effect = [first, second]
    with email_service.smtp_batch():
        with pytest.raises(email_service.EmailSendError):
            email_service.send_email("a@example.com", "Hello", "Body")
        email_service.send_email("b@example.com", "Hello", "Body")
    first.close.assert_called_once()
    second.sendmail.assert_called_once()
    second.quit.assert_called_once()


def test_a_server_gone_at_goodbye_is_ignored(smtp):
    smtp.return_value.quit.side_effect = smtplib.SMTPServerDisconnected("gone")
    with email_service.smtp_batch():
        email_service.send_email("a@example.com", "Hello", "Body")
    smtp.return_value.sendmail.assert_called_once()


def test_a_batch_with_nothing_sent_opens_nothing(smtp):
    with email_service.smtp_batch():
        pass
    smtp.assert_not_called()


def test_a_connection_failure_in_a_batch_is_reported(smtp):
    smtp.side_effect = OSError("unreachable")
    with (
        email_service.smtp_batch(),
        pytest.raises(email_service.EmailSendError),
    ):
        email_service.send_email("a@example.com", "Hello", "Body")


def test_a_request_dispatch_goes_to_the_background(app):
    app.config["EMAIL_IN_BACKGROUND"] = True
    try:
        with (
            app.test_request_context("/"),
            patch.object(ns.threading, "Thread") as thread,
            patch.object(ns, "_dispatch_now") as now,
        ):
            ns.dispatch("snag_reported", 1, {"subject": "S"}, [2])
    finally:
        app.config.pop("EMAIL_IN_BACKGROUND")
    now.assert_not_called()
    assert thread.call_args.kwargs["args"] == (
        app,
        "snag_reported",
        1,
        {"subject": "S"},
        [2],
    )
    thread.return_value.start.assert_called_once()


def test_a_daily_check_dispatch_stays_in_its_thread(app):
    app.config["EMAIL_IN_BACKGROUND"] = True
    try:
        with (
            app.test_request_context("/"),
            patch.object(ns.threading, "Thread") as thread,
            patch.object(ns, "_dispatch_now") as now,
        ):
            ns.dispatch("arc_expiry", 1, {}, subject_ref="aircraft:1")
    finally:
        app.config.pop("EMAIL_IN_BACKGROUND")
    thread.assert_not_called()
    now.assert_called_once_with("arc_expiry", 1, {}, None, "aircraft:1")


def test_the_background_thread_sends_in_an_app_context(app):
    from flask import has_app_context  # pyright: ignore[reportMissingImports]

    seen = []
    with patch.object(
        ns, "_dispatch_now", side_effect=lambda *a: seen.append((a, has_app_context()))
    ):
        ns._dispatch_in_background(app, "snag_reported", 1, {"subject": "S"}, None)
    assert seen == [(("snag_reported", 1, {"subject": "S"}, None), True)]
