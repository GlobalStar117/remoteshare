"""python -m humanwrite [--host H] [--port P] [--open] [--show-key]"""
from __future__ import annotations

import argparse
import logging
import threading
import webbrowser

import uvicorn

from . import config as cfgmod


def main():
    ap = argparse.ArgumentParser(description="HumanWrite API server")
    ap.add_argument("--host")
    ap.add_argument("--port", type=int)
    ap.add_argument("--open", action="store_true", help="open the playground in the browser")
    ap.add_argument("--show-key", action="store_true", help="print the API key(s) and exit")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s", datefmt="%H:%M:%S")
    s = cfgmod.load()
    if a.show_key:
        print("\n".join(s.api_keys) or "(no keys configured)")
        return
    host, port = a.host or s.host, a.port or s.port
    from .server import create_app

    app = create_app(s)
    url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '::') else host}:{port}"
    print(f"HumanWrite {s.backend} backend  |  playground {url}/  |  API docs {url}/docs")
    if a.open:
        threading.Timer(1.5, lambda: webbrowser.open(url + "/")).start()
    uvicorn.run(app, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
