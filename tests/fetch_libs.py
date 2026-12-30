"""Downloads the libraries that kapsle.html loads from the net, once, for the browser tests.

    uv run python tests/fetch_libs.py

The tests answer the page's requests from these files, so a test run needs no network. A file whose checksum differs
from the one below is refused.
"""

from __future__ import annotations

import base64
import hashlib
import os
import sys
import tempfile
import urllib.request
from pathlib import Path

CACHE = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "kapsle" / "test-libs"

NPM = "https://cdn.jsdelivr.net/npm/"
SHA384 = {
    NPM + "dexie@3.2.4/dist/dexie.min.js": "vG8R9Zn5YZHCeXt9gLNp8MnsUCqmIy7HPxhdOdLGa/30/c8uZXFrrN0iKGID/ZvC",
    NPM + "jszip@3.10.1/dist/jszip.min.js": "+mbV2IY1Zk/X1p/nWllGySJSUN8uMs+gUAN10Or95UBH0fpj6GfKgPmgC5EXieXG",
    NPM + "tesseract.js@5.1.1/dist/tesseract.min.js": "GJqSu7vueQ9qN0E9yLPb3Wtpd7OrgK8KmYzC8T1IysG1bcvxvIO4qtYR/D3A991F",
    NPM + "tesseract.js@5.1.1/dist/worker.min.js": "zxn+VqofFzXpH99dUb3fa4ywoSBQJPy6/6oEaJHPlblZXr53a0g1Jl6720vgSzB7",
    NPM + "tesseract.js-core@5.1.0/tesseract-core-simd-lstm.wasm.js": (
        "Tjuac0QRXwtcZBXit5BuSOz0GZsegf0gd/Kw7bivsOZ5D7psVooCXKZyu5qxo/L4"
    ),
    NPM + "@techstark/opencv-js@4.8.0-release.10/dist/opencv.js": (
        "ep0BDz2QoMxstQVXvgidEI/KMP7KM0/Pltu8BqcrwV+GjUmlIuNtYnLgI7XyWrrV"
    ),
    "https://tessdata.projectnaptha.com/4.0.0/pol.traineddata.gz": (
        "Df0jMMTINsmzGXvAKNQrrSel4mA3bP3rGKyJ+Srl911C1CtVcjHwSkpGEb4rUIsv"
    ),
    "https://tessdata.projectnaptha.com/4.0.0/eng.traineddata.gz": (
        "bU4PcJLjEjKdIn7s09uKX4NpMPH2ZyApTe8VWX+c5jNGCk3bumt+lhZtlOA7ujK1"
    ),
}


def local_path(url: str) -> Path:
    return CACHE / url.removeprefix("https://").replace("/", "_")


def is_good(url: str, data: bytes) -> bool:
    return base64.b64encode(hashlib.sha384(data).digest()).decode() == SHA384[url]


def missing() -> list[str]:
    """The libraries that are not here yet, or not as they should be."""
    return [u for u in SHA384 if not local_path(u).is_file() or not is_good(u, local_path(u).read_bytes())]


def main() -> int:
    CACHE.mkdir(parents=True, exist_ok=True)
    bad = 0
    for url in missing():
        with urllib.request.urlopen(url, timeout=60) as res:
            data = res.read()
        if not is_good(url, data):
            print(f"REFUSED, the checksum differs: {url}", file=sys.stderr)
            bad += 1
            continue
        with tempfile.NamedTemporaryFile(dir=CACHE, delete=False) as tmp:
            tmp.write(data)
        os.replace(tmp.name, local_path(url))
        print(f"{len(data) / 1e6:6.1f} MB  {url}")
    print(f"{len(SHA384) - bad} of {len(SHA384)} libraries are in {CACHE}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
