#!/usr/bin/env python3
"""DBMetron local client."""

from dbmetron.api import create_app
from dbmetron.settings import PORT

app = create_app()
if __name__ == "__main__":
    print(f"DBMetron • http://127.0.0.1:{PORT}")
    app.run("127.0.0.1", PORT, threaded=True, debug=False)
