"""Testumgebung: eigenes UMC_HOME und ein lokaler Download-Server statt download.checkmk.com.

Aufruf im Projektverzeichnis:  python3 -m unittest discover -s tests -t .
"""
import functools
import http.server
import os
import tempfile
import threading
from pathlib import Path

HOME_DIR = Path(tempfile.mkdtemp(prefix="umc-home-"))
DL_DIR = Path(tempfile.mkdtemp(prefix="umc-dl-"))

class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


_handler = functools.partial(_Quiet, directory=str(DL_DIR))
_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _handler)
threading.Thread(target=_server.serve_forever, daemon=True).start()

GNUPG_DIR = Path(tempfile.mkdtemp(prefix="umc-gnupg-"))
GNUPG_DIR.chmod(0o700)
os.environ["GNUPGHOME"] = str(GNUPG_DIR)          # Repo-Schluessel der Tests nie im echten Schluesselbund
os.environ["UMC_HOME"] = str(HOME_DIR)
os.environ["UMC_SECRETS"] = str(HOME_DIR / "secrets")
os.environ["UMC_DL_BASE"] = f"http://127.0.0.1:{_server.server_address[1]}"
os.environ.setdefault("NO_COLOR", "1")
