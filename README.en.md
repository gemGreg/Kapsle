# Kapsle

A catalogue of bottle caps. You photograph many caps at once; the page finds each of them, cuts it out, names its
colours and reads its text. You can then search the caps by tag and colour and note which box each one lies in. The
interface is in Polish.

[Polski](README.md)

## Start

You need [uv](https://docs.astral.sh/uv/) and a browser. Python 3.10 or newer; uv downloads it if there is none.

```sh
git clone https://github.com/gemGreg/Kapsle.git
cd Kapsle
uv run uvicorn server:app --host 127.0.0.1 --port 8090
```

Open <http://localhost:8090>. No login is needed.

You can also open the file `kapsle.html` itself in a browser, with no server. The first use needs the internet: the
libraries (OpenCV, Tesseract, Dexie, JSZip) and the language data for reading text are downloaded.

## Two modes

| | local | server |
|---|---|---|
| login | none | a Google account listed in `ALLOWED_EMAILS` |
| where the data is | in this one browser | on the server, in the folder `data/` |
| backup | by hand only: "Zapisz ZIP" | every night, by itself |

In both modes the caps are found and read in the browser. In local mode the photos never leave the computer.

**Local mode:** clearing the browser's data deletes the catalogue. Use "Zapisz ZIP" (save ZIP) after each session. The
address `http://localhost:8090` and the file `kapsle.html` opened from the disk have separate catalogues.

## Working with caps

1. "Wybierz wiele zdjęć (kolejka)": add photos. It works best when the caps do not touch and the background is plain.
2. Check the circles it found. "Czułość tła" (background sensitivity) and "Rozmiar okręgów" (circle size) change them.
3. "Wytnij i zapisz" (cut and save). The caps go into the catalogue with their colours and the text that was read.
4. Correct tags, colours and notes in the details of a cap. Boxes and their tabs are in a window of their own.

"Otwórz ZIP (zastąp)" replaces the whole catalogue with the archive. The photo queue is not part of the ZIP.

## Server mode

1. In the [Google Cloud Console](https://console.cloud.google.com/apis/credentials) create an OAuth client ID of the
   type "Web application".
2. Under "Authorized JavaScript origins" enter `http://localhost` and `http://localhost:8090`, and for a server on the
   net its `https://…` address as well.
3. Copy `.env.example` to `.env` and fill in `GOOGLE_CLIENT_ID` and `ALLOWED_EMAILS`.
4. Restart the server and log in on the page.

All settings are described in `.env.example`. An admin sees the collections of the others but cannot change them; the
thumbnails in the queue are the only exception.

An example systemd service, with the steps to install it and Tailscale Funnel, is in `kapsle.service`.

## Backups of the server

Every night at 03:00 the server writes `data/backups/kapsle-backup-<date>.zip` with the database and all pictures, and
keeps the last five. They lie on the same disk as the data, so copy them elsewhere, too.

To restore one, with the server stopped:

```sh
mv data ../kapsle-old-data
mkdir data
unzip ../kapsle-old-data/backups/kapsle-backup-2026-01-31_03-00-00.zip -d data
```

Everyone has to log in again afterwards, unless `SESSION_SECRET` is set in `.env`.

## Tests

```sh
uv run python tests/fetch_libs.py   # once: 33 MB of libraries into ~/.cache/kapsle/test-libs
uv run --group dev pytest
```

They need Chromium or Google Chrome; `KAPSLE_TEST_BROWSER` names another path. The tests use temporary folders, never
touch `data/` and do not use the net.

## Known limits

- Gold and brown are not recognised: gold comes out as yellow, brown as orange.
- Light text on a dark cap may stay unread.
- Caps clearly smaller than the others in the photo are left out.
- The size of uploaded files is not limited.
- The button "Zagraj w puzzle" (play a puzzle) opens `/puzzle/` at the same address. That is a separate game,
  [gemGreg/Puzzle](https://github.com/gemGreg/Puzzle); the Kapsle server does not serve it.

## Licence

[MIT](LICENSE)
