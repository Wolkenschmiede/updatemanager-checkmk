"""Herstellersignatur der rpm-Spiegel (RHEL-Familie, SUSE) pruefen.

Jedes Paket, das reposync laedt, muss mit einem Schluessel des Herstellers signiert sein.
Die Schluessel werden je Betriebssystem-Profil gehalten:

  state/vendor-keys/<profil>/<fingerabdruck>.asc   ein Schluessel je Datei (armored)

Herkunft: die Schluessel-Adressen im Profil ('gpg_keys', https-Adressen oder Dateien auf dem
Update-Server) oder ein manueller Import (`updatemanager-checkmk vendor-keys import`).
Beim ersten Laden werden die Fingerabdruecke festgehalten (state.json -> vendor_keys) und im Log
angezeigt; spaeter geladene Schluessel muessen dazu passen. Den Fingerabdruck einmal mit der
Seite des Herstellers vergleichen.
"""
import shutil
import subprocess
import tempfile
import urllib.request
from pathlib import Path

from .common import STATE_DIR, load_state, now, update_state

KEY_DIR = STATE_DIR / "vendor-keys"
OK_STATUS = "digests signatures OK"


class VendorKeyError(Exception):
    pass


# ================================================================ Schluessel
def _gpg(home, *args, data=None):
    return subprocess.run(["gpg", "--homedir", str(home), "--batch", "--no-tty", *args],
                          input=data, capture_output=True, timeout=120)


def split_keys(data):
    """Armored/binaere Schluesseldaten -> {fingerabdruck: armored_text} (nur Primaerschluessel)."""
    if not shutil.which("gpg"):
        raise VendorKeyError("gpg fehlt auf dem Update-Server (Paket gnupg)")
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        home.chmod(0o700)
        r = _gpg(home, "--import", data=data)
        if r.returncode not in (0, 2):
            raise VendorKeyError("Schluessel nicht lesbar: " + r.stderr.decode(errors="replace")[-200:])
        out = _gpg(home, "--with-colons", "--fingerprint").stdout.decode(errors="replace")
        fprs, prim = [], False
        for line in out.splitlines():
            f = line.split(":")
            if f[0] == "pub":
                prim = True
            elif f[0] == "fpr" and prim:
                fprs.append(f[9].upper())
                prim = False
        res = {}
        for fpr in fprs:
            res[fpr] = _gpg(home, "--armor", "--export", fpr).stdout.decode()
        if not res:
            raise VendorKeyError("keine Schluessel in den Daten gefunden")
        return res


def _load_source(src, opener=None):
    src = str(src).strip()
    if src.startswith("https://"):
        op = opener or (lambda u: urllib.request.urlopen(u, timeout=30))
        with op(src) as r:
            return r.read()
    if src.startswith("http://"):
        raise VendorKeyError(f"{src}: nur https-Adressen oder Dateien auf dem Update-Server erlaubt")
    p = Path(src).expanduser()
    if not p.is_file():
        raise VendorKeyError(f"{src}: Datei nicht gefunden")
    return p.read_bytes()


def pinned(pid):
    return (load_state().get("vendor_keys", {}).get(pid) or {}).get("fprs", [])


def key_files(pid):
    d = KEY_DIR / pid
    return sorted(d.glob("*.asc")) if d.exists() else []


def store_keys(pid, keys, source, log, allow_new=False):
    """Schluessel ablegen. Ohne allow_new muessen bereits festgehaltene Fingerabdruecke passen."""
    known = set(pinned(pid))
    fresh = [f for f in keys if f not in known]
    if known and fresh and not allow_new:
        raise VendorKeyError(f"{source}: unbekannter Fingerabdruck {', '.join(fresh)} – erwartet {', '.join(sorted(known))}. "
                        "Hat der Hersteller den Schluessel gewechselt? Fingerabdruck auf dessen Seite pruefen und "
                        "mit 'updatemanager-checkmk vendor-keys import' bewusst aufnehmen.")
    d = KEY_DIR / pid
    d.mkdir(parents=True, exist_ok=True)
    for fpr, text in keys.items():
        (d / f"{fpr}.asc").write_text(text)
        if fpr in fresh:
            log.warn(f"  {pid}: Herstellerschluessel aufgenommen – Fingerabdruck {fpr} (Quelle {source}). "
                     "Bitte einmal mit der Seite des Herstellers vergleichen.")

    def _save(s):
        e = s.setdefault("vendor_keys", {}).setdefault(pid, {"fprs": [], "sources": []})
        e["fprs"] = sorted(set(e.get("fprs", [])) | set(keys))
        if source not in e.setdefault("sources", []):
            e["sources"].append(source)
        e["time"] = now().isoformat(timespec="seconds")
    update_state(_save)
    return list(keys)


def loaded_sources(pid):
    return (load_state().get("vendor_keys", {}).get(pid) or {}).get("sources", [])


def ensure_keys(p, log, opener=None):
    """Schluessel eines Profils bereitstellen.

    Jede hinterlegte Quelle wird genau einmal geladen und ihr Fingerabdruck festgehalten. Eine neu eingetragene
    Quelle (bewusste Aenderung im Menue) darf einen neuen Schluessel mitbringen; bereits geladene Quellen werden
    nicht erneut abgerufen. Sind Schluessel festgehalten, die Dateien aber weg, muessen neu geladene passen.
    """
    pid = p["id"]
    sources = [str(s).strip() for s in p.get("gpg_keys", []) if str(s).strip()]
    done = set(loaded_sources(pid))
    have_files = bool(key_files(pid))
    problems = []
    for src in sources:
        if src in done and have_files:
            continue
        try:
            keys = split_keys(_load_source(src, opener))
            store_keys(pid, keys, src, log, allow_new=src not in done)
        except VendorKeyError as e:
            if "unbekannter Fingerabdruck" in str(e):
                raise                   # geaenderter Schluessel einer bekannten Quelle: nie still uebergehen
            problems.append(str(e))
        except Exception as e:
            problems.append(f"{src}: nicht ladbar ({e})")
    files = key_files(pid)
    for msg in problems:
        if files:
            log.warn(f"  {pid}: Schluesselquelle uebersprungen – {msg}")
    if not files:
        raise VendorKeyError(f"{pid}: kein Signaturschluessel des Herstellers vorhanden"
                             + (f" ({'; '.join(problems)})" if problems else "")
                             + " – im Menue Repository -> Betriebssysteme eintragen oder 'updatemanager-checkmk "
                             f"vendor-keys import {pid} DATEI' (z. B. /etc/pki/rpm-gpg/RPM-GPG-KEY-... von einem "
                             "System dieses Betriebssystems)")
    return files


def reset_keys(pid):
    shutil.rmtree(KEY_DIR / pid, ignore_errors=True)
    update_state(lambda s: s.setdefault("vendor_keys", {}).pop(pid, None))


# ================================================================ Pruefung
class RpmVerifier:
    """Prueft rpm-Pakete mit rpmkeys gegen eine eigene, temporaere Schluesseldatenbank."""

    def __init__(self, keyfiles):
        if not shutil.which("rpmkeys"):
            raise VendorKeyError("rpmkeys fehlt – RPM-Werkzeuge installieren (Menue 9 -> 2)")
        if not keyfiles:
            raise VendorKeyError("keine Schluessel")
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "db"
        self.db.mkdir()
        for k in keyfiles:
            r = subprocess.run(["rpmkeys", "--dbpath", str(self.db), "--import", str(k)],
                               capture_output=True, timeout=60)
            if r.returncode:
                raise VendorKeyError(f"Schluessel {Path(k).name} nicht importierbar: "
                                + (r.stderr or r.stdout).decode(errors="replace")[-200:])

    def close(self):
        self._tmp.cleanup()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    def check(self, files, batch=200):
        """{datei: (ok, text)} fuer alle Dateien. ok nur bei gueltiger Signatur eines bekannten Schluessels."""
        res = {}
        files = [str(f) for f in files]
        for i in range(0, len(files), batch):
            chunk = files[i:i + batch]
            r = subprocess.run(["rpmkeys", "--dbpath", str(self.db), "--checksig", *chunk],
                               capture_output=True, timeout=3600)
            seen = {}
            for line in (r.stdout + r.stderr).decode(errors="replace").splitlines():
                path, sep, status = line.rpartition(": ")
                if sep and path in chunk:
                    seen[path] = status.strip()
            for f in chunk:
                st = seen.get(f)
                res[f] = (st == OK_STATUS, st or "keine Ausgabe von rpmkeys")
        for f in [f for f, (ok, _) in res.items() if not ok][:10]:   # Grund fuer die ersten Fehler
            r = subprocess.run(["rpmkeys", "--dbpath", str(self.db), "--checksig", "-v", f],
                               capture_output=True, timeout=600)
            detail = [ln.strip() for ln in (r.stdout + r.stderr).decode(errors="replace").splitlines()
                      if "NOT OK" in ln or "NOKEY" in ln or "BAD" in ln or "not signed" in ln.lower()]
            if detail:
                res[f] = (False, "; ".join(detail[:3]))
        return res
