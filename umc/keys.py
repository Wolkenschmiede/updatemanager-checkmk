"""Signierschlüssel der beiden Repos.

  Freigabe-Repo (Repo 2)  repo.gpg_key        – dem vertrauen Kunden und Master
  Test-Repo     (Repo 1)  repo.test_gpg_key   – dem vertrauen nur Labor-Systeme und Systeme im Kanal "Sofort"

Neue Schlüssel bekommen eine zufällige Passphrase, die im Secrets-Verzeichnis liegt (Rechte 600):
  <secrets>/repo-key-passphrase   (Freigabe)
  <secrets>/test-key-passphrase   (Test)
Ein Freigabe-Schlüssel aus einer Version vor 0.4.7 hat keine Passphrase und bleibt so (sonst müssten alle
Systeme neu vorbereitet werden); 'updatemanager-checkmk release-key new' ersetzt ihn bei Bedarf.
"""
import os
import secrets
import socket
import subprocess
from pathlib import Path

from .common import SECRETS_DIR, run

PROD, TEST = "freigabe", "test"
KEY_SETTING = {PROD: "gpg_key", TEST: "test_gpg_key"}
PASS_FILE = {PROD: SECRETS_DIR / "repo-key-passphrase", TEST: SECRETS_DIR / "test-key-passphrase"}
UID = {PROD: "Checkmk Update Repo (Freigabe)", TEST: "Checkmk Update Repo (Test)"}


def fpr(cfg, kind):
    return cfg["repo"].get(KEY_SETTING[kind]) or ""


def passphrase_file(kind):
    f = PASS_FILE[kind]
    return f if f.exists() else None


def secret_keys():
    rc, out = run(["gpg", "--batch", "--list-secret-keys", "--with-colons"], mutating=False, quiet=True)
    res, cur = [], None
    for line in out.splitlines() if rc == 0 else []:
        f = line.split(":")
        if f[0] == "sec":
            cur = {"fpr": None, "uid": ""}
            res.append(cur)
        elif f[0] == "fpr" and cur and cur["fpr"] is None:
            cur["fpr"] = f[9]
        elif f[0] == "uid" and cur and not cur["uid"]:
            cur["uid"] = f[9]
    return [k for k in res if k["fpr"]]


def have_secret(cfg, kind):
    k = fpr(cfg, kind)
    return bool(k) and any(x["fpr"] == k for x in secret_keys())


def create(cfg, kind, log):
    """Neuen Schlüssel mit zufälliger Passphrase anlegen und eintragen. Liefert den Fingerabdruck."""
    SECRETS_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(SECRETS_DIR, 0o700)
    pf = PASS_FILE[kind]
    old_umask = os.umask(0o077)
    try:
        pf.write_text(secrets.token_urlsafe(32) + "\n")
    finally:
        os.umask(old_umask)
    os.chmod(pf, 0o600)
    uid = f"{UID[kind]} <repo@{socket.gethostname()}>"
    before = {k["fpr"] for k in secret_keys()}
    r = subprocess.run(["gpg", "--batch", "--yes", "--pinentry-mode", "loopback", "--passphrase-file", str(pf),
                        "--quick-gen-key", uid, "rsa4096", "sign", "never"], capture_output=True, timeout=600)
    match = [k for k in secret_keys() if k["fpr"] not in before and k["uid"] == uid]
    if r.returncode or len(match) != 1:
        log.err(f"Schlüssel für das {kind}-Repo konnte nicht erzeugt werden: "
                + r.stderr.decode(errors="replace")[-200:])
        return None
    cfg["repo"][KEY_SETTING[kind]] = match[-1]["fpr"]
    log.ok(f"Neuer Signierschlüssel für das {'Freigabe' if kind == PROD else 'Test'}-Repo: {match[-1]['fpr']}")
    return match[-1]["fpr"]


def ensure_test_key(cfg, log):
    if have_secret(cfg, TEST):
        return True
    return bool(create(cfg, TEST, log))


def aptly_args(cfg, kind):
    k = fpr(cfg, kind)
    if not k:
        return []
    a = [f"-gpg-key={k}", "-batch"]
    pf = passphrase_file(kind)
    if pf:
        a.append(f"-passphrase-file={pf}")
    return a


def gpg_sign_args(cfg, kind):
    """Argumente für gpg --detach-sign mit dem Schlüssel des Repos."""
    a = ["gpg", "--batch", "--yes", "-u", fpr(cfg, kind)]
    pf = passphrase_file(kind)
    if pf:
        a += ["--pinentry-mode", "loopback", "--passphrase-file", str(pf)]
    return a


def sign_file(cfg, kind, path, log=None):
    """Datei abgesetzt signieren (<datei>.asc). Liefert True bei Erfolg."""
    if not fpr(cfg, kind):
        return False
    rc, _ = run(gpg_sign_args(cfg, kind) + ["--detach-sign", "--armor", "-o", f"{path}.asc", str(path)],
                log, quiet=True)
    return rc == 0


def export(cfg, kinds, armor=True):
    """Öffentliche Schlüssel exportieren (armored Text oder binäre Bytes)."""
    fprs = [fpr(cfg, k) for k in kinds if fpr(cfg, k)]
    if not fprs:
        return b"" if not armor else ""
    args = ["gpg", "--batch", "--export"] + (["--armor"] if armor else []) + fprs
    r = subprocess.run(args, capture_output=True, timeout=60)
    if r.returncode:
        return b"" if not armor else ""
    return r.stdout.decode() if armor else r.stdout


def verify_detached(cfg, kind, path):
    """Prüfen, ob <datei>.asc eine gültige Signatur des Repo-Schlüssels ist."""
    k = fpr(cfg, kind)
    sig = Path(f"{path}.asc")
    if not k or not sig.exists():
        return False
    r = subprocess.run(["gpg", "--batch", "--status-fd", "1", "--verify", str(sig), str(path)],
                       capture_output=True, timeout=120)
    out = r.stdout.decode(errors="replace")
    return r.returncode == 0 and any(ln.startswith("[GNUPG:] VALIDSIG") and k.upper() in ln.upper()
                                     for ln in out.splitlines())
