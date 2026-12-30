"""The server through its HTTP interface, logged in through the real login route."""

from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import zipfile
from datetime import datetime, timedelta

import pytest
from conftest import ADMIN, OTHER, USER
from fastapi.testclient import TestClient

PNG = b"\x89PNG\r\n\x1a\n" + b"png-body"
JPEG = b"\xff\xd8\xff\xe0" + b"jpeg-body"
WEBP = b"RIFF\x10\x00\x00\x00WEBP" + b"webp-body"


@pytest.fixture
def client(app_server):
    with TestClient(app_server.app, raise_server_exceptions=False) as c:
        yield c


def login(client, email):
    client.cookies.clear()
    res = client.post("/api/auth/google", json={"credential": f"google-says:{email}"})
    assert res.status_code == 200, res.text
    return res.json()["user"]


def add_caps(client, *caps, image=WEBP, mime="image/webp"):
    """Each cap is a dict of metadata; every one gets the same picture."""
    meta = [{"fileIndex": i, "hasImage": True, **cap} for i, cap in enumerate(caps)]
    files = [("images", (f"cap{i}.webp", image, mime)) for i in range(len(caps))]
    res = client.post("/api/caps/batch", data={"metadata": json.dumps(meta)}, files=files)
    assert res.status_code == 200, res.text
    return res.json()["caps"]


def add_photo(client, name="sheet.jpg", image=JPEG, mime="image/jpeg", **meta):
    res = client.post(
        "/api/queue/items",
        data={"metadata": json.dumps([{"name": name, **meta}])},
        files=[("images", (name, image, mime))],
    )
    assert res.status_code == 200, res.text
    return res.json()["items"][0]


def media_files(app_server):
    return sorted(p for p in app_server.MEDIA_DIR.rglob("*") if p.is_file())


# --- login -----------------------------------------------------------------------------------------------------------


def test_the_page_is_served(client):
    res = client.get("/")
    assert res.status_code == 200
    assert "Katalog i Analizator Kapsli" in res.text


@pytest.mark.parametrize(
    ("method", "url"),
    [
        ("GET", "/api/state"),
        ("GET", "/api/export-zip"),
        ("GET", "/api/media/caps/1"),
        ("POST", "/api/caps/bulk-delete"),
        ("DELETE", "/api/queue/items"),
        ("GET", "/api/admin/users"),
    ],
)
def test_nothing_without_a_login(client, method, url):
    assert client.request(method, url, json={"ids": [1]} if method == "POST" else None).status_code == 401


@pytest.mark.parametrize(
    ("credential", "status"),
    [("forged", 401), ("google-says:stranger@example.com", 403), (f"google-says:unverified:{USER}", 403)],
)
def test_login_refuses(client, credential, status):
    assert client.post("/api/auth/google", json={"credential": credential}).status_code == status
    assert client.get("/api/auth/me").json()["authenticated"] is False


def test_a_changed_session_cookie_is_no_login(client):
    login(client, USER)
    token = client.cookies["kapsle_session"]
    client.cookies.clear()
    client.cookies.set("kapsle_session", ("A" if token[0] != "A" else "B") + token[1:])
    assert client.get("/api/state").status_code == 401


def test_logout(client):
    login(client, USER)
    assert client.get("/api/state").status_code == 200
    client.post("/api/auth/logout")
    assert client.get("/api/state").status_code == 401


# --- caps, boxes, queue ---------------------------------------------------------------------------------------------


def test_a_cap_from_upload_to_delete(client, app_server):
    login(client, USER)
    (cap,) = add_caps(client, {"tags": ["Zywiec", "zywiec "], "colors": ["Czerwony/biały"], "ocrText": "ZYWIEC"})
    assert cap["tags"] == ["zywiec"]
    assert client.get(cap["imageUrl"]).content == WEBP

    res = client.put(f"/api/caps/{cap['id']}", json={"notes": "z wymiany"})
    assert (res.json()["notes"], res.json()["ocrText"]) == ("z wymiany", "ZYWIEC")

    res = client.post("/api/caps/bulk-update", json={"ids": [cap["id"]], "op": "add_tags", "values": ["IPA"]})
    assert res.json()["caps"][0]["tags"] == ["zywiec", "ipa"]

    assert len(media_files(app_server)) == 1
    assert client.post("/api/caps/bulk-delete", json={"ids": [cap["id"]]}).json() == {"deletedCount": 1}
    assert client.get("/api/state").json()["caps"] == []
    assert media_files(app_server) == []


def test_one_user_never_reaches_the_caps_of_another(client):
    login(client, OTHER)
    (theirs,) = add_caps(client, {"tags": ["theirs"]})
    box = client.post("/api/boxes", json={"name": "Theirs"}).json()

    login(client, USER)
    (mine,) = add_caps(client, {"boxId": box["id"]})
    assert mine["boxId"] is None
    assert client.get(theirs["imageUrl"]).status_code == 404
    assert client.put(f"/api/caps/{theirs['id']}", json={"notes": "x"}).status_code == 404
    assert client.put(f"/api/boxes/{box['id']}", json={"name": "x"}).status_code == 404
    assert client.post("/api/caps/bulk-delete", json={"ids": [theirs["id"]]}).json() == {"deletedCount": 0}

    login(client, OTHER)
    assert [c["tags"] for c in client.get("/api/state").json()["caps"]] == [["theirs"]]


def test_boxes(client):
    login(client, USER)
    box = client.post("/api/boxes", json={"name": "Polska"}).json()
    assert client.post("/api/boxes", json={"name": " polska "}).status_code == 409
    (cap,) = add_caps(client, {})
    res = client.post(
        "/api/caps/bulk-update", json={"ids": [cap["id"]], "op": "set_box", "boxId": box["id"], "boxTab": "2"}
    )
    assert (res.json()["caps"][0]["boxId"], res.json()["caps"][0]["boxTab"]) == (box["id"], "2")
    client.delete(f"/api/boxes/{box['id']}")
    (cap,) = client.get("/api/state").json()["caps"]
    assert (cap["boxId"], cap["boxTab"]) == (None, "1")


def test_a_queued_photo_with_cut_caps_cannot_be_deleted(client, app_server):
    login(client, USER)
    kept, free = add_photo(client, "a.jpg"), add_photo(client, "b.jpg")
    source = client.post(f"/api/queue/items/{kept['id']}/ensure-source").json()["sourceImage"]
    (cap,) = add_caps(client, {"sourceImageId": source["id"]})
    client.put(f"/api/queue/items/{kept['id']}", json={"status": "processed", "savedCapIds": [cap["id"]]})

    assert client.delete(f"/api/queue/items/{kept['id']}").status_code == 409
    assert client.delete(f"/api/source-images/{source['id']}").status_code == 409
    assert client.delete("/api/queue/items").json() == {"deletedCount": 1, "keptIds": [kept["id"]]}
    assert client.get(free["url"]).status_code == 404


# --- admin ----------------------------------------------------------------------------------------------------------


def test_admin_routes(client):
    login(client, USER)
    (cap,) = add_caps(client, {"tags": ["seen"]})
    for url in ("/api/admin/users", f"/api/admin/preview/state?email={USER}", f"/api/admin/media/caps/{cap['id']}"):
        assert client.get(url).status_code == 403

    login(client, ADMIN)
    preview = client.get("/api/admin/preview/state", params={"email": USER}).json()
    assert [c["tags"] for c in preview["caps"]] == [["seen"]]
    assert client.get(preview["caps"][0]["imageUrl"]).content == WEBP


# --- ZIP and backups ------------------------------------------------------------------------------------------------


def test_zip_round_trip(client):
    login(client, USER)
    box = client.post("/api/boxes", json={"name": "Polska"}).json()
    source = client.post(
        "/api/source-images", files={"file": ("s.jpg", JPEG, "image/jpeg")}, data={"name": "s.jpg"}
    ).json()
    add_caps(client, {"tags": ["ipa"], "boxId": box["id"], "boxTab": "3", "sourceImageId": source["id"], "notes": "n"})
    archive = client.get("/api/export-zip").content

    def send(mode):
        res = client.post(f"/api/import-zip?mode={mode}", files={"file": ("k.zip", archive, "application/zip")})
        assert res.status_code == 200, res.text
        return client.get("/api/state").json()

    for mode, count in (("replace", 1), ("merge", 2)):
        state = send(mode)
        assert (len(state["caps"]), len(state["boxes"]), len(state["sourceImages"])) == (count, 1, count)
        cap = state["caps"][-1]
        assert (cap["tags"], cap["boxTab"], cap["notes"]) == (["ipa"], "3", "n")
        assert cap["boxId"] == state["boxes"][0]["id"]
        assert client.get(cap["imageUrl"]).content == WEBP
        assert client.get(f"/api/media/sources/{cap['sourceImageId']}").content == JPEG


def test_backup_holds_everything_and_old_ones_go(client, app_server, tmp_path):
    login(client, USER)
    add_caps(client, {"tags": ["saved"]})
    start = datetime(2026, 1, 1, 3, 0)
    made = [app_server.create_backup_zip(start + timedelta(days=n)) for n in range(7)]
    assert sorted(app_server.BACKUP_DIR.iterdir()) == made[-5:]

    with zipfile.ZipFile(made[-1]) as zf:
        zf.extract("kapsle.db", tmp_path)
        assert [zf.read(n) for n in zf.namelist() if n.startswith("media/")] == [WEBP]
    with sqlite3.connect(tmp_path / "kapsle.db") as conn:
        assert conn.execute("SELECT tags_json FROM caps").fetchall() == [('["saved"]',)]
    conn.close()


# --- faults that were there ------------------------------------------------------------------------------------------


HTML = b"<script>alert(document.domain)</script>"
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'


@pytest.mark.parametrize(("raw", "mime"), [(HTML, "text/html"), (SVG, "image/svg+xml"), (HTML, "image/png")])
def test_only_pictures_are_taken(client, app_server, raw, mime):
    """An upload used to keep the type its sender gave it, and was served as that: a page on the app's own address."""
    login(client, USER)
    item = add_photo(client)
    before = media_files(app_server)
    file = ("x.png", raw, mime)
    answers = [
        client.post("/api/caps/batch", data={"metadata": '[{"fileIndex": 0}]'}, files=[("images", file)]),
        client.post("/api/queue/items", data={"metadata": "[]"}, files=[("images", file)]),
        client.post("/api/source-images", files={"file": file}),
        client.post(f"/api/queue/items/{item['id']}/thumbnail", files={"thumbnail": file}),
    ]
    assert [a.status_code for a in answers] == [400] * 4
    assert media_files(app_server) == before


@pytest.mark.parametrize(
    ("raw", "mime"),
    [
        (JPEG, "image/jpeg"),
        (PNG, "image/png"),
        (WEBP, "image/webp"),
        (b"GIF89a....", "image/gif"),
        (b"BM\x00\x00\x00\x00....", "image/bmp"),
        (b"\x00\x00\x00\x1cftypavif\x00\x00\x00\x00", "image/avif"),
        (b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00", "image/heic"),
        (b"\x00\x00\x00\x18ftypmif1\x00\x00\x00\x00", "image/heif"),
    ],
)
def test_pictures_of_phones_and_browsers_are_taken(client, raw, mime):
    login(client, USER)
    item = add_photo(client, image=raw, mime="application/octet-stream")
    res = client.get(item["url"])
    assert (res.content, res.headers["content-type"]) == (raw, mime)
    assert res.headers["x-content-type-options"] == "nosniff"


def test_a_page_stored_before_is_handed_out_as_a_download(client, app_server):
    login(client, USER)
    (cap,) = add_caps(client, {})
    with app_server.get_db() as conn:
        conn.execute("UPDATE caps SET image_mime = 'text/html'")
    res = client.get(cap["imageUrl"])
    assert res.headers["content-type"] == "application/octet-stream"
    assert res.headers["content-disposition"].startswith("attachment")


def test_a_page_in_a_zip_is_kept_but_never_shown(client):
    """A restore is not refused for one odd file; the file comes back as a download."""
    login(client, USER)
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("caps/page.webp", HTML)
        zf.writestr("metadata.json", json.dumps({"caps": [{"imageFile": "caps/page.webp"}]}))
    res = client.post("/api/import-zip", files={"file": ("k.zip", archive.getvalue(), "application/zip")})
    assert res.status_code == 200
    (cap,) = client.get("/api/state").json()["caps"]
    res = client.get(cap["imageUrl"])
    assert (res.content, res.headers["content-type"]) == (HTML, "application/octet-stream")


def test_folders_named_in_the_env_file_are_used(tmp_path, app_server):
    """They used to be read before .env was, so only systemd's EnvironmentFile could set them."""
    shutil.copy(app_server.__file__, tmp_path / "server.py")
    (tmp_path / ".env").write_text(f"KAPSLE_DATA_DIR={tmp_path}/caps\nKAPSLE_BACKUP_DIR={tmp_path}/copies\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith("KAPSLE_")}
    code = "import server; print(server.DATA_DIR, server.BACKUP_DIR)"
    out = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=env, capture_output=True, text=True, check=True)
    assert out.stdout.split() == [f"{tmp_path}/caps", f"{tmp_path}/copies"]


@pytest.mark.parametrize(
    "bad",
    [
        "text",
        {"fileIndex": "x"},
        {"createdAt": "yesterday"},
        {"boxId": {"a": 1}},
    ],
)
def test_a_batch_with_bad_metadata_leaves_nothing_behind(client, app_server, bad):
    login(client, USER)
    res = client.post(
        "/api/caps/batch",
        data={"metadata": json.dumps([{"fileIndex": 0}, bad])},
        files=[("images", ("a.webp", WEBP, "image/webp")), ("images", ("b.webp", WEBP, "image/webp"))],
    )
    assert res.status_code == 400
    assert client.get("/api/state").json()["caps"] == []
    assert media_files(app_server) == []


@pytest.mark.parametrize(
    "bad",
    [
        {"imageFile": "caps/a.webp", "createdAt": "yesterday"},
        {"imageFile": "caps/broken.webp"},
    ],
)
def test_a_bad_zip_changes_nothing(client, app_server, bad):
    login(client, USER)
    add_caps(client, {"tags": ["old"]})
    before = media_files(app_server)
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("caps/a.webp", WEBP)
        zf.writestr("caps/broken.webp", b"RIFF" + b"to be broken")
        zf.writestr("metadata.json", json.dumps({"caps": [{"imageFile": "caps/a.webp"}, bad]}))
    raw = archive.getvalue().replace(b"to be broken", b"is broken...")
    res = client.post("/api/import-zip?mode=replace", files={"file": ("k.zip", raw, "application/zip")})
    assert res.status_code == 400
    assert [c["tags"] for c in client.get("/api/state").json()["caps"]] == [["old"]]
    assert media_files(app_server) == before


def test_files_stay_when_only_the_answer_is_lost(client, app_server):
    """The caps are in the database by then: cleaning up after a lost connection would take their pictures away."""
    login(client, USER)
    item = add_photo(client)

    async def drops_the_answer(scope, receive, send):
        async def lost(message):
            raise OSError("connection lost")

        await app_server.app(scope, receive, lost if scope["type"] == "http" else send)

    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("caps/a.webp", WEBP)
        zf.writestr("metadata.json", json.dumps({"caps": [{"imageFile": "caps/a.webp"}]}))
    unlucky = TestClient(drops_the_answer, raise_server_exceptions=False, cookies=client.cookies)
    image = ("a.webp", WEBP, "image/webp")
    for url, sent in (
        ("/api/caps/batch", {"data": {"metadata": '[{"fileIndex": 0}]'}, "files": [("images", image)]}),
        ("/api/queue/items", {"data": {"metadata": "[]"}, "files": [("images", image)]}),
        ("/api/source-images", {"files": {"file": image}}),
        (f"/api/queue/items/{item['id']}/thumbnail", {"files": {"thumbnail": image}}),
        (f"/api/queue/items/{item['id']}/ensure-source", {}),
        ("/api/import-zip?mode=merge", {"files": {"file": ("k.zip", archive.getvalue(), "application/zip")}}),
    ):
        try:
            unlucky.post(url, **sent)
        except OSError:
            pass

    state = client.get("/api/state").json()
    assert (len(state["caps"]), len(state["queueItems"]), len(state["sourceImages"])) == (2, 2, 2)
    urls = [c["imageUrl"] for c in state["caps"]] + [i["url"] for i in state["queueItems"] + state["sourceImages"]]
    urls += [i["thumbUrl"] for i in state["queueItems"] if i["thumbUrl"]]
    assert len(urls) == 7
    assert [u for u in urls if client.get(u).status_code != 200] == []
