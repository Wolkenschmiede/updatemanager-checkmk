"""Hilfen fuer die Tests: Test-Schluessel, signierte Checkmk-.deb (dpkg-sig-Format) und signierte rpm-Pakete.

Benoetigt gpg, ar und – fuer die rpm-Tests – rpmbuild, rpmsign und rpmkeys.
"""
import hashlib
import os
import shutil
import subprocess
import tempfile
from pathlib import Path


def have(*progs):
    return all(shutil.which(p) for p in progs)


class TestKey:
    """Ein GnuPG-Schluessel ohne Passphrase in einem eigenen Verzeichnis."""

    def __init__(self, uid):
        self.dir = Path(tempfile.mkdtemp(prefix="umc-key-"))
        self.home = self.dir / "gnupg"
        self.home.mkdir(mode=0o700)
        self.uid = uid
        self.gpg("--passphrase", "", "--quick-gen-key", uid, "rsa2048", "sign", "never")
        out = self.gpg("--with-colons", "--list-keys", uid).stdout.decode()
        self.fpr = next(ln.split(":")[9] for ln in out.splitlines() if ln.startswith("fpr"))

    def gpg(self, *args, data=None):
        return subprocess.run(["gpg", "--homedir", str(self.home), "--batch", "--no-tty", *args],
                              input=data, capture_output=True, check=True)

    def public(self):
        return self.gpg("--armor", "--export", self.fpr).stdout

    def clearsign(self, text):
        return self.gpg("--clearsign", "-u", self.fpr, data=text.encode()).stdout

    def cleanup(self):
        shutil.rmtree(self.dir, ignore_errors=True)


def make_deb(path, key, data=b"payload", tamper=False, extra_member=False, signed=True):
    """Checkmk-artiges .deb mit dpkg-sig-Signatur im Archiv-Mitglied _gpgbuilder."""
    work = Path(tempfile.mkdtemp(prefix="umc-deb-"))
    members = {"debian-binary": b"2.0\n", "control.tar.gz": b"control" + os.urandom(16),
               "data.tar.xz": data}
    lines = ["Version: 4", "Signer: ", "Date: Mon Dec 14 10:00:00 2026", "Role: builder", "Files: "]
    for n, d in members.items():
        lines.append(f"\t{hashlib.md5(d).hexdigest()} {hashlib.sha1(d).hexdigest()} {len(d)} {n}")
    if tamper:
        members["data.tar.xz"] = data + b"X"
    if extra_member:
        members["postinst-extra"] = b"#!/bin/sh\n"
    order = list(members)
    for n in order:
        (work / n).write_bytes(members[n])
    if signed:
        (work / "_gpgbuilder").write_bytes(key.clearsign("\n".join(lines) + "\n"))
        order.append("_gpgbuilder")
    path = Path(path)
    path.unlink(missing_ok=True)
    subprocess.run(["ar", "rc", str(path.resolve()), *order], cwd=work, check=True, capture_output=True)
    shutil.rmtree(work, ignore_errors=True)
    return path


def make_rpm(path, key=None, name="check-mk-community-2.5.0p1"):
    """Minimales noarch-rpm, optional mit key signiert."""
    top = Path(tempfile.mkdtemp(prefix="umc-rpm-"))
    (top / "SPECS").mkdir()
    (top / "SPECS" / "t.spec").write_text(
        f"Name: {name}\nVersion: 1\nRelease: 38\nSummary: t\nLicense: MIT\nBuildArch: noarch\n"
        "%description\nt\n%files\n")
    subprocess.run(["rpmbuild", "--quiet", "--define", f"_topdir {top}", "-bb", str(top / "SPECS" / "t.spec")],
                   check=True, capture_output=True)
    built = next((top / "RPMS").rglob("*.rpm"))
    path = Path(path)
    shutil.copyfile(built, path)
    if key:
        subprocess.run(["rpmsign", "--define", f"_gpg_name {key.uid}", "--define", f"_gpg_path {key.home}",
                        "--addsign", str(path)], check=True, capture_output=True)
    shutil.rmtree(top, ignore_errors=True)
    return path


def tamper_file(path, offset=-200):
    data = bytearray(Path(path).read_bytes())
    data[offset] ^= 0xFF
    Path(path).write_bytes(bytes(data))
