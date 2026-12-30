"""The page in a real browser, on a drawn sheet of caps."""

from __future__ import annotations

import base64
import io
import json
import re
import zipfile

import fetch_libs
import pytest
from conftest import ROOT, USER

# x, y, radius, colour of the cap, colour of the text, text
CAPS = [
    (220, 220, 110, "#c81e1e", "#ffffff", "ZYWIEC"),
    (560, 230, 110, "#1d4ed8", "#ffffff", "PERLA"),
    (900, 220, 110, "#facc15", "#111111", "LECH"),
    (380, 560, 110, "#c81e1e", "#ffffff", "TYSKIE"),
    (740, 570, 110, "#111111", "#ffffff", "KSIAZECE"),
]

DRAW = """(caps) => {
    const c = Object.assign(document.createElement('canvas'), { width: 1120, height: 800 });
    const x = c.getContext('2d');
    x.fillStyle = '#f4f1ea';
    x.fillRect(0, 0, c.width, c.height);
    for (const [cx, cy, r, colour, ink, text] of caps) {
        x.beginPath(); x.arc(cx, cy, r, 0, 7); x.fillStyle = colour; x.fill();
        x.fillStyle = ink; x.font = 'bold 34px sans-serif'; x.textAlign = 'center'; x.textBaseline = 'middle';
        x.fillText(text, cx, cy);
    }
    return c.toDataURL('image/png').split(',')[1];
}"""


def draw(browser, caps):
    page = browser.new_page()
    png = base64.b64decode(page.evaluate(DRAW, caps))
    page.close()
    return {"name": "sheet.png", "mimeType": "image/png", "buffer": png}


@pytest.fixture(scope="session")
def sheet(browser):
    return draw(browser, CAPS)


def wait_for_step(page, word, button):
    """The page writes its message first and enables the button when everything after it is done, too."""
    page.wait_for_function(
        """([word, button]) => document.getElementById('batchProgressLabel').innerText.includes(word)
            && !document.getElementById(button).disabled""",
        arg=[word, button],
    )


def forget_message(page):
    page.evaluate("() => { document.getElementById('batchProgressLabel').textContent = ''; }")


def add_photos(page, *photos):
    forget_message(page)
    page.set_input_files("#multiImageInput", list(photos))
    wait_for_step(page, "Dodano", "batchUploadBtn")


def cut_and_save(page):
    forget_message(page)
    page.click("#saveCapsBtn")
    wait_for_step(page, "Zapisano", "saveCapsBtn")


def caps_of(page):
    return page.evaluate(
        "async () => (await (await initDatabase()).caps.toArray()).map(c => ({ id: c.id, colors: c.colors, tags: c.tags }))"
    )


@pytest.mark.parametrize(
    ("login", "address"),
    [(None, "/"), (USER, "/"), (None, (ROOT / "kapsle.html").as_uri())],
    ids=["in the browser", "on the server", "the bare file, no server"],
)
def test_a_photo_becomes_caps_that_survive_a_reload(new_page, sheet, login, address):
    page = new_page(login, address)
    add_photos(page, sheet)
    circles = page.evaluate("() => currentCircles.map(c => [c.x, c.y, c.r])")
    assert len(circles) == len(CAPS)
    for x, y, r, *_ in CAPS:
        assert any(abs(cx - x) < 6 and abs(cy - y) < 6 and abs(cr - r) < 15 for cx, cy, cr in circles), circles

    page.uncheck("#enableOcrCheckbox")
    cut_and_save(page)
    page.reload()
    page.wait_for_function("(n) => document.querySelectorAll('#capGrid .cap-card').length === n", arg=len(CAPS))
    page.wait_for_function("() => [...document.querySelectorAll('#capGrid img')].slice(0, 1).every(i => i.naturalWidth > 100)")
    assert sum(c["colors"][0] == "czerwony" for c in caps_of(page)) == 2
    assert page.said == []


def test_text_on_a_cap_becomes_a_tag(new_page, sheet):
    page = new_page()
    add_photos(page, sheet)
    cut_and_save(page)
    assert "lech" in {t for c in caps_of(page) for t in c["tags"]}


# --- faults that were there ------------------------------------------------------------------------------------------


@pytest.fixture
def expired(new_page, sheet):
    """Caps 1 to 5 on the server, other caps 1 to 5 in this browser, and a login that ends while the page is open."""
    page = new_page(USER)
    add_photos(page, sheet)
    page.uncheck("#enableOcrCheckbox")
    cut_and_save(page)
    page.evaluate(
        """async () => (await initLocalDexieDatabase()).caps.bulkAdd(
            [1, 2, 3, 4, 5].map(n => ({ tags: ['local' + n], colors: [], notes: '', createdAt: n, updatedAt: n })))"""
    )
    page.expire = page.context.clear_cookies
    yield page
    assert [e for e in new_page.errors if "Sesja wygas" not in e] == []
    new_page.errors.clear()


LOCAL = """async () => (await (await initLocalDexieDatabase()).caps.toArray()).map(c => [c.id, c.tags[0], c.notes])"""
UNTOUCHED = [[n, f"local{n}", ""] for n in range(1, 6)]


def wait_for_local_mode(page):
    page.wait_for_function("() => document.getElementById('authPanelRow').innerText.includes('Tryb lokalny')")


def test_after_the_login_ends_delete_does_not_hit_other_caps(expired):
    page = expired
    page.click("#capGrid .cap-card[data-cap-id='2'] img")
    page.expire()
    page.click("text=Usuń zaznaczone")
    wait_for_local_mode(page)
    page.click("text=Usuń zaznaczone")
    assert page.evaluate(LOCAL) == UNTOUCHED
    page.wait_for_function("() => document.getElementById('capGrid').innerText.includes('local2')")
    assert page.inner_text("#selectedCount") == "0"
    assert "Sesja wygasła" in page.inner_text("#authInlineError")


def test_after_the_login_ends_an_open_cap_is_not_saved_over_another(expired):
    page = expired
    page.click("#capGrid .cap-card[data-cap-id='2'] .zoom-btn")
    page.fill("#modalNotesInput", "from the server")
    page.expire()
    page.click("text=Zapisz zmiany")
    wait_for_local_mode(page)
    page.evaluate("() => saveCapModalChanges()")
    assert page.evaluate(LOCAL) == UNTOUCHED


@pytest.mark.parametrize("mime", ["text/html", "image/svg+xml"])
def test_a_page_in_a_zip_does_not_run_when_its_picture_is_opened(new_page, mime):
    script = "localStorage.setItem('ran', 'yes')"
    svg = f'<svg xmlns="http://www.w3.org/2000/svg"><script>{script}</script></svg>'
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("source-images/a.jpg", svg if mime == "image/svg+xml" else f"<script>{script}</script>")
        source = {"file": "source-images/a.jpg", "name": "a.jpg", "mimeType": mime}
        zf.writestr("metadata.json", json.dumps({"caps": [], "sourceImages": [source]}))
    page = new_page()
    file = {"name": "k.zip", "mimeType": "application/zip", "buffer": archive.getvalue()}
    with page.expect_event("dialog", lambda d: d.message.startswith("Zastąpiono katalog")):
        page.set_input_files("#importZipInput", file)
    with page.expect_download(timeout=5000) as download:
        page.evaluate(
            """async () => openBackedUpImageById(
                (await (await initLocalDexieDatabase()).sourceImages.toCollection().primaryKeys())[0])"""
        )
    assert download.value.url.startswith("blob:")
    assert page.evaluate("() => localStorage.getItem('ran')") is None


def test_finding_caps_gives_its_memory_back(new_page, browser):
    """The small cap is one that detection leaves out: it goes another way through the loop."""
    page = new_page()
    add_photos(page, draw(browser, [*CAPS, (1040, 700, 65, "#c81e1e", "#ffffff", "")]))
    seen, kept, circles = page.evaluate(
        """() => {
            const seen = [], get = cv.MatVector.prototype.get;
            cv.MatVector.prototype.get = function (i) { const m = get.call(this, i); seen.push(m); return m; };
            const circles = detectCirclesFromCanvas(cleanCanvas, getSensitivityValue());
            cv.MatVector.prototype.get = get;
            return [seen.length, seen.filter(m => !m.isDeleted()).length, circles.length];
        }"""
    )
    assert (seen, kept, circles) == (6, 0, 5)


def test_every_library_is_named_by_version_and_checksum():
    html = (ROOT / "kapsle.html").read_text(encoding="utf-8")
    scripts = re.findall(r'"(https://cdn\.jsdelivr\.net/[^"]+\.js)",\s*"sha384-([^"]+)"', html)
    assert len(scripts) == 4
    assert [url for url, checksum in scripts if fetch_libs.SHA384.get(url) != checksum] == []
    assert re.findall(r"cdn\.jsdelivr\.net/npm/(?:@[^/]+/)?[^/@]+@(?!\d+\.\d+\.\d+)", html) == []


def test_a_changed_library_does_not_run(new_page):
    (url,) = [u for u in fetch_libs.SHA384 if u.endswith("tesseract.min.js")]
    new_page.changed.add(url)
    page = new_page()
    assert page.evaluate("() => [typeof Dexie, typeof JSZip, typeof Tesseract]") == ["function", "function", "undefined"]
