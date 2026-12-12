from __future__ import annotations

import argparse
import io
import os
import re
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

if __package__:
    from .paths import data_root
else:  # executed directly, e.g. by the systemd unit
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from paths import data_root

ROOT = data_root()
SITE = ROOT / "site" / "current"
SCREENSHOTS = (ROOT / "screenshots").resolve()
#: Written by fetch_markets.py outside the site build, which is replaced daily.
MARKETS = ROOT / "markets.json"
#: Material shared by link under /test/, kept outside the daily site build.
TEST = (ROOT / "test").resolve()
_RANGE = re.compile(r"bytes=(\d{0,18})-(\d{0,18})")
#: Largest slice one range response holds in memory; clients ask again for the rest.
_RANGE_CHUNK = 8 << 20


def _is_test(request_path: str) -> bool:
    return request_path == "/test" or request_path.startswith("/test/")


class PreviewHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(SITE), **kwargs)

    def translate_path(self, path: str) -> str:
        request_path = unquote(urlsplit(path).path)
        if request_path == "/assets/markets.json":
            return str(MARKETS)
        prefix = "/_screenshots/"
        if request_path.startswith(prefix):
            name = request_path.removeprefix(prefix)
            if "/" in name or name not in {
                "start-desktop.png",
                "start-mobile.png",
                "article-desktop.png",
                "article-mobile.png",
            }:
                return str(SCREENSHOTS / "__not_found__")
            return str(SCREENSHOTS / name)
        if _is_test(request_path):
            target = (TEST / request_path.removeprefix("/test").lstrip("/")).resolve()
            if not target.is_relative_to(TEST):
                return str(TEST / "__not_found__")
            return str(target)
        return super().translate_path(path)

    def send_head(self):
        # Safari plays video only from servers that answer byte-range requests.
        match = _RANGE.fullmatch((self.headers.get("Range") or "").strip())
        if not match or not any(match.groups()) or not _is_test(unquote(urlsplit(self.path).path)):
            return super().send_head()
        path = self.translate_path(self.path)
        if not os.path.isfile(path):
            return super().send_head()
        size = os.path.getsize(path)
        first, last = match.groups()
        if first:
            start, end = int(first), min(int(last), size - 1) if last else size - 1
        else:
            start, end = max(size - int(last), 0), size - 1
        end = min(end, start + _RANGE_CHUNK - 1)
        if start >= size or start > end:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.end_headers()
            return None
        with open(path, "rb") as source:
            source.seek(start)
            body = source.read(end - start + 1)
        self.send_response(206)
        self.send_header("Content-Type", self.guess_type(path))
        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        return io.BytesIO(body)

    def list_directory(self, path):
        self.send_error(404)
        return None


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), PreviewHandler)
    print(f"ALMANYA24 preview: http://127.0.0.1:{args.port}/", flush=True)
    server.serve_forever()
