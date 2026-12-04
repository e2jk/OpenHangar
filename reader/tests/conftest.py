"""Fixtures shared by the reader's tests."""

import threading
from http.server import ThreadingHTTPServer

import pytest
from openhangar_reader import service


@pytest.fixture
def server(monkeypatch):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), service.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    monkeypatch.setattr(service.State, "reader", None)
    monkeypatch.setattr(service.State, "error", None)
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
