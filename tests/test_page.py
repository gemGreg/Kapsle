"""The page in a real browser, on a drawn sheet of caps."""

from __future__ import annotations

import base64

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
