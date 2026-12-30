"""Shared fixtures. Every test gets a data folder of its own; the real data/ and .env are never used."""

from __future__ import annotations

import os
import shutil
import socket
import sys
import tempfile
import threading
from pathlib import Path

import fetch_libs
import pytest
import uvicorn
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

USER = "user@example.com"
OTHER = "other@example.com"
ADMIN = "admin@example.com"
CLIENT_ID = "test-client-id"

# server.py reads its settings and makes its data folder while it is imported, so all of this comes first.
# A value set here wins over a line in a developer's own .env.
_import_dir = tempfile.TemporaryDirectory(prefix="kapsle-import-")
os.environ.update(
    KAPSLE_DATA_DIR=_import_dir.name,
    KAPSLE_BACKUP_DIR=str(Path(_import_dir.name) / "backups"),
    GOOGLE_CLIENT_ID=CLIENT_ID,
    ALLOWED_EMAILS=f"{USER},{OTHER}:user,{ADMIN}:admin",
    ADMIN_EMAILS="",
    SESSION_SECRET="only-for-tests",
    SESSION_TTL_SECONDS="3600",
    BACKUP_ENABLED="0",
    BACKUP_TIME="03:00",
    BACKUP_KEEP="5",
)

import server


def pytest_unconfigure() -> None:
    _import_dir.cleanup()


@pytest.fixture
def app_server(tmp_path, monkeypatch):
    """The server module on an empty data folder, with only Google's own check of the token replaced."""
    data = tmp_path / "data"
    monkeypatch.setattr(server, "DATA_DIR", data)
    monkeypatch.setattr(server, "MEDIA_DIR", data / "media")
    monkeypatch.setattr(server, "BACKUP_DIR", data / "backups")
    monkeypatch.setattr(server, "DB_PATH", data / "kapsle.db")

    def verify(credential, _request, audience):
        if audience != CLIENT_ID or not credential.startswith("google-says:"):
            raise ValueError("bad token")
        email = credential.removeprefix("google-says:")
        return {
            "iss": "https://accounts.google.com",
            "email": email.removeprefix("unverified:"),
            "email_verified": not email.startswith("unverified:"),
            "name": email.split("@")[0],
        }

    monkeypatch.setattr(server.google_id_token, "verify_oauth2_token", verify)
    return server


# --- the page in a real browser -------------------------------------------------------------------------------------


@pytest.fixture
def live_server(app_server):
    """The app on a free port of this machine; the address is the fixture's value."""
    up = threading.Event()

    class Server(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            up.set()

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    web = Server(uvicorn.Config(app_server.app, log_level="warning"))
    thread = threading.Thread(target=web.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    while not up.wait(0.05):
        assert thread.is_alive(), "the test server stopped while it was starting"
    yield f"http://localhost:{sock.getsockname()[1]}"
    web.should_exit = True
    thread.join(timeout=10)
    sock.close()
    assert not thread.is_alive(), "the test server did not stop"


@pytest.fixture(scope="session")
def browser():
    """Chromium that reaches this machine only: anything else goes to a proxy that is not there."""
    not_here = fetch_libs.missing()
    assert not not_here, "run `uv run python tests/fetch_libs.py` first, missing: " + ", ".join(not_here)
    installed = os.environ.get("KAPSLE_TEST_BROWSER") or shutil.which("chromium") or shutil.which("google-chrome")
    # Chromium leaves files in TMPDIR after it has closed.
    with tempfile.TemporaryDirectory(prefix="kapsle-chromium-") as tmp, sync_playwright() as p:
        chromium = p.chromium.launch(
            executable_path=installed,  # None: the one from `uv run --group dev playwright install chromium`
            env={**os.environ, "TMPDIR": tmp},
            proxy={"server": "http://127.0.0.1:9", "bypass": "localhost,127.0.0.0/8,[::1]"},
        )
        yield chromium
        chromium.close()


@pytest.fixture
def new_page(browser, live_server):
    """Opens the app in a browser profile of its own; the libraries come from tests/fetch_libs.py's folder."""
    contexts = []
    errors = []

    changed = set()

    def library(route):
        url = route.request.url
        if url == "https://accounts.google.com/gsi/client":  # Google's login button: the tests log in without it
            route.fulfill(body="", content_type="text/javascript")
            return
        if url not in fetch_libs.SHA384:
            errors.append(f"asked the net for {url}")
            route.abort()
            return
        route.fulfill(
            body=fetch_libs.local_path(url).read_bytes() + (b"\n// changed" if url in changed else b""),
            content_type="application/gzip" if url.endswith(".gz") else "text/javascript",
            headers={"access-control-allow-origin": "*"},
        )

    def open_page(login=None, address="/"):
        context = browser.new_context(base_url=live_server)
        contexts.append(context)
        context.route(lambda url: not url.startswith((live_server, "file:", "blob:", "data:")), library)
        if login:
            res = context.request.post("/api/auth/google", data={"credential": f"google-says:{login}"})
            assert res.ok, res.text()
        page = context.new_page()
        page.said = []  # every alert and confirm of the page, each answered with OK

        def answer(dialog):
            page.said.append(dialog.message)
            dialog.accept()

        page.on("dialog", answer)
        page.on("pageerror", lambda e: errors.append(f"error in the page: {e}"))
        page.goto(address)
        page.wait_for_function("() => cvReady && document.getElementById('catalogStats').innerText.includes('kapsli')")
        return page

    open_page.errors = errors
    open_page.changed = changed  # addresses of libraries that arrive with other bytes than they should
    yield open_page
    for context in contexts:
        context.close()
    assert errors == []
