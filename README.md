# Kapsle

Katalog kapsli od butelek. Robisz zdjęcie wielu kapsli naraz, a strona znajduje każdy z nich, wycina go, rozpoznaje
kolory i odczytuje napisy. Potem możesz szukać kapsli po tagach i kolorach oraz zapisać, w którym pudełku leżą.

[English](README.en.md)

## Uruchomienie

Potrzebne są [uv](https://docs.astral.sh/uv/) i przeglądarka. Python 3.10 lub nowszy; jeśli go nie ma, uv go pobierze.

```sh
git clone https://github.com/gemGreg/Kapsle.git
cd Kapsle
uv run uvicorn server:app --host 127.0.0.1 --port 8090
```

Otwórz <http://localhost:8090>. Logowanie nie jest potrzebne.

Można też otworzyć w przeglądarce sam plik `kapsle.html`, bez serwera. Przy pierwszym użyciu potrzebny jest internet:
biblioteki (OpenCV, Tesseract, Dexie, JSZip) i dane językowe OCR są pobierane z sieci.

## Dwa tryby

| | lokalny | serwerowy |
|---|---|---|
| logowanie | brak | konto Google z listy `ALLOWED_EMAILS` |
| gdzie są dane | w tej jednej przeglądarce | na serwerze, w folderze `data/` |
| kopia zapasowa | tylko ręcznie: „Zapisz ZIP” | co noc, automatycznie |

W obu trybach kapsle są wykrywane i odczytywane w przeglądarce. W trybie lokalnym zdjęcia nie opuszczają komputera.

**Tryb lokalny:** wyczyszczenie danych przeglądarki usuwa katalog. Po każdej sesji użyj „Zapisz ZIP”. Adres
`http://localhost:8090` i plik `kapsle.html` otwarty z dysku mają osobne katalogi.

## Praca z kapslami

1. „Wybierz wiele zdjęć (kolejka)” i dodaj zdjęcia. Najlepiej, gdy kapsle się nie stykają, a tło jest jednolite.
2. Sprawdź znalezione okręgi. „Czułość tła” i „Rozmiar okręgów” zmieniają wynik.
3. „Wytnij i zapisz”. Kapsle trafiają do katalogu z kolorami i odczytanym napisem.
4. Popraw tagi, kolory i notatki w szczegółach kapsla. Pudełka i ich zakładki są w osobnym oknie.

„Otwórz ZIP (zastąp)” zastępuje cały katalog zawartością archiwum. Kolejka zdjęć nie wchodzi do pliku ZIP.

## Tryb serwerowy

1. W [Google Cloud Console](https://console.cloud.google.com/apis/credentials) utwórz identyfikator klienta OAuth typu
   „Aplikacja internetowa”.
2. W „Autoryzowane źródła JavaScript” wpisz `http://localhost` i `http://localhost:8090`, a dla serwera w sieci także
   jego adres `https://…`.
3. Skopiuj `.env.example` do `.env`, wpisz `GOOGLE_CLIENT_ID` i `ALLOWED_EMAILS`.
4. Uruchom serwer ponownie i zaloguj się na stronie.

Wszystkie ustawienia są opisane w `.env.example`. Administrator widzi kolekcje innych osób, ale nie może ich zmieniać;
jedynym wyjątkiem są miniatury w kolejce.

Przykładowa usługa systemd, z opisem instalacji i Tailscale Funnel, jest w `kapsle.service`.

## Kopie zapasowe serwera

Co noc o 03:00 powstaje `data/backups/kapsle-backup-<data>.zip` z bazą i wszystkimi obrazami; zostaje pięć ostatnich.
Kopie leżą na tym samym dysku co dane, więc warto przenosić je także gdzie indziej.

Przywracanie, przy zatrzymanym serwerze:

```sh
mv data ../kapsle-stare-dane
mkdir data
unzip ../kapsle-stare-dane/backups/kapsle-backup-2026-01-31_03-00-00.zip -d data
```

Po przywróceniu każdy musi zalogować się ponownie, chyba że `SESSION_SECRET` jest ustawiony w `.env`.

## Testy

```sh
uv run python tests/fetch_libs.py   # raz: 33 MB bibliotek do ~/.cache/kapsle/test-libs
uv run --group dev pytest
```

Potrzebny jest Chromium albo Google Chrome; inną ścieżkę podaje zmienna `KAPSLE_TEST_BROWSER`. Testy używają folderów
tymczasowych, nie ruszają `data/` i nie łączą się z siecią.

## Znane ograniczenia

- Kolory złoty i brązowy nie są rozpoznawane: złoty wychodzi jako żółty, brązowy jako pomarańczowy.
- Jasny napis na ciemnym kapslu bywa nieodczytany.
- Kapsle wyraźnie mniejsze od pozostałych na zdjęciu są pomijane.
- Rozmiar wgrywanych plików nie jest ograniczony.
- Przycisk „Zagraj w puzzle” otwiera `/puzzle/` pod tym samym adresem. To osobna gra,
  [gemGreg/Puzzle](https://github.com/gemGreg/Puzzle); serwer Kapsli jej nie udostępnia.

## Licencja

[MIT](LICENSE)
