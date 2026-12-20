"""Serve a release folder over HTTP with range requests, to test a locally
built pack in the app before publishing it.

The app reads single tiles with HTTP range requests, which Python's
http.server does not answer. Stage the release with make_manifest.py and a
local --base-url first, then serve its upload folder:

    python pipeline/make_manifest.py --release dev --base-url http://127.0.0.1:8765
    python pipeline/serve_local.py build/dev/upload --port 8765

and start the app with
    --dart-define=LAKE_MAP=true
    --dart-define=LAKE_PACK_MANIFEST_URL=http://127.0.0.1:8765/manifest.json

On an Android phone over USB, forward the port first: adb reverse tcp:8765 tcp:8765.
"""

from __future__ import annotations

import argparse
import os
import re
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

RANGE = re.compile(r"bytes=(\d*)-(\d*)$")


class RangeHandler(SimpleHTTPRequestHandler):
    def send_head(self):
        path = self.translate_path(self.path)
        header = self.headers.get("Range")
        if not header or os.path.isdir(path) or not os.path.isfile(path):
            return super().send_head()
        m = RANGE.match(header.strip())
        size = os.path.getsize(path)
        if not m or (not m[1] and not m[2]):
            self.send_error(416, "Unsupported range")
            return None
        if m[1]:
            start = int(m[1])
            end = min(int(m[2]), size - 1) if m[2] else size - 1
        else:  # suffix range: the last N bytes
            start, end = max(0, size - int(m[2])), size - 1
        if start > end or start >= size:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.end_headers()
            return None
        f = open(path, "rb")  # noqa: SIM115 (closed by copyfile below)
        f.seek(start)
        self.send_response(206)
        self.send_header("Content-Type", self.guess_type(path))
        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        self._remaining = end - start + 1
        return f

    def copyfile(self, source, outputfile):
        remaining = getattr(self, "_remaining", None)
        if remaining is None:
            return super().copyfile(source, outputfile)
        try:
            while remaining > 0:
                block = source.read(min(1 << 16, remaining))
                if not block:
                    break
                outputfile.write(block)
                remaining -= len(block)
        finally:
            self._remaining = None
            source.close()

    def do_OPTIONS(self):  # noqa: N802 (http.server naming)
        self.send_response(204)
        self.send_header("Access-Control-Allow-Headers", "Range")
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
        self.end_headers()

    def end_headers(self):
        # Lets a browser build read the pack too (GitHub releases do not).
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Expose-Headers", "Content-Range, Content-Length")
        super().end_headers()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--bind", default="127.0.0.1")
    args = parser.parse_args()
    handler = partial(RangeHandler, directory=args.folder)
    print(f"serving {args.folder} on http://{args.bind}:{args.port}/", flush=True)
    ThreadingHTTPServer((args.bind, args.port), handler).serve_forever()


if __name__ == "__main__":
    main()
