"""Start the installed dashboard, optionally inheriting the wizard's bound socket."""

import argparse
import json
import os
import webbrowser
from pathlib import Path
from urllib.request import urlopen

from werkzeug.serving import make_server

from .core import environment


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--socket", type=int)
    args = parser.parse_args()
    cfg = json.loads(Path("install.json").read_text())
    for key, name in [
        ("DBMETRON_DATA", "data"),
        ("YCSB_HOME", "ycsb"),
        ("DBMETRON_SSH", "ssh"),
    ]:
        if os.getenv(key):
            cfg[name] = os.environ[key]
    os.environ.update(environment(cfg))
    from dbmetron.api import create_app
    from dbmetron.settings import PORT

    url = f"http://127.0.0.1:{PORT}"
    if args.socket is None:
        try:
            with urlopen(url + "/api/engines", timeout=1) as response:
                existing = json.load(response)
            if "ip_engines" in existing and "engines" in existing:
                print("DBMetron is already running at " + url)
                if not args.no_browser:
                    webbrowser.open(url + "/#setup")
                return
        except (OSError, ValueError):
            pass
    server = make_server("127.0.0.1", PORT, create_app(), threaded=True, fd=args.socket)
    if args.socket is not None:
        os.close(args.socket)
    print("DBMetron • " + url, flush=True)
    if not args.no_browser:
        webbrowser.open(url + "/#setup")
    with server:
        server.serve_forever()


if __name__ == "__main__":
    main()
