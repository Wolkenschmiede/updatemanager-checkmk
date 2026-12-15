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


def make_real_deb(path, key, package, version="0.noble", payload="1", signed=True):
    """Echtes .deb (dpkg-deb) mit angehaengter dpkg-sig-Signatur (_gpgbuilder) – aptly kann es aufnehmen."""
    work = Path(tempfile.mkdtemp(prefix="umc-rdeb-"))
    pkg = work / "pkg"
    (pkg / "DEBIAN").mkdir(parents=True)
    (pkg / "DEBIAN" / "control").write_text(
        f"Package: {package}\nVersion: {version}\nArchitecture: amd64\nMaintainer: Test <t@example.com>\n"
        f"Description: Testpaket\n")
    (pkg / "opt").mkdir()
    (pkg / "opt" / "inhalt.txt").write_text(payload + "\n")
    out = work / "out.deb"
    subprocess.run(["dpkg-deb", "--root-owner-group", "-b", str(pkg), str(out)], check=True, capture_output=True)
    if signed:
        mem = work / "m"
        mem.mkdir()
        subprocess.run(["ar", "x", str(out)], cwd=mem, check=True)
        names = subprocess.run(["ar", "t", str(out)], capture_output=True, text=True, check=True).stdout.split()
        lines = ["Version: 4", "Signer: ", "Date: Mon Dec 14 10:00:00 2026", "Role: builder", "Files: "]
        for n in names:
            d = (mem / n).read_bytes()
            lines.append(f"\t{hashlib.md5(d).hexdigest()} {hashlib.sha1(d).hexdigest()} {len(d)} {n}")
        (work / "_gpgbuilder").write_bytes(key.clearsign("\n".join(lines) + "\n"))
        subprocess.run(["ar", "r", str(out), "_gpgbuilder"], cwd=work, check=True, capture_output=True)
    path = Path(path)
    shutil.copyfile(out, path)
    shutil.rmtree(work, ignore_errors=True)
    return path


def plain_deb(path, package, version):
    """Unsigniertes .deb fuer simulierte OS-Spiegel."""
    work = Path(tempfile.mkdtemp(prefix="umc-pdeb-"))
    (work / "pkg" / "DEBIAN").mkdir(parents=True)
    (work / "pkg" / "DEBIAN" / "control").write_text(
        f"Package: {package}\nVersion: {version}\nArchitecture: amd64\nMaintainer: T <t@x>\nDescription: t\n")
    subprocess.run(["dpkg-deb", "--root-owner-group", "-b", str(work / "pkg"), str(path)], check=True,
                   capture_output=True)
    shutil.rmtree(work, ignore_errors=True)
    return Path(path)


def signed_by(path_or_text, expect_fpr, detached=None):
    """Prueft eine InRelease-Datei (oder Datei + .asc) gegen einen erwarteten Schluessel."""
    args = ["gpg", "--batch", "--status-fd", "1", "--verify"]
    args += [str(detached), str(path_or_text)] if detached else [str(path_or_text)]
    r = subprocess.run(args, capture_output=True, text=True)
    return r.returncode == 0 and any(ln.startswith("[GNUPG:] VALIDSIG") and expect_fpr.upper() in ln.upper()
                                     for ln in r.stdout.splitlines())
