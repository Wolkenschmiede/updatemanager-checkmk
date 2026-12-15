"""Repos als Archiv: Export (tar / tar.gz) und Import mit Signaturpruefung.

Export (repo-export)
  Ein Archiv mit dem veroeffentlichten Stand eines Repos (Freigabe oder Test), wahlweise nur ein Betriebssystem
  und/oder nur die Checkmk-Pakete:
    <name>/README.txt          Inhalt, Pruefung, Import
    <name>/manifest.json(.asc) was drin ist (Checkmk-Versionen mit SHA256, OS-Staende), signiert mit dem Repo-Schluessel
    <name>/SHA256SUMS(.asc)    Pruefsummen: Checkmk-Pakete, signierte Metadaten, Freigabe-Protokolle
    <name>/keys/               oeffentlicher Schluessel des Repos (und von Checkmk)
    <name>/repo/               der veroeffentlichte Baum – laesst sich direkt per Webserver ausliefern
  OS-Pakete sind ueber die signierten Metadaten abgesichert (apt: Release -> Packages -> SHA256 je Paket;
  rpm: repomd.xml.asc und Herstellersignatur je Paket).

Import (repo-import)
  1. Archiv sicher entpacken (keine absoluten Pfade, kein '..', keine Geraete)
  2. manifest.json und SHA256SUMS: Signatur eines vertrauenswuerdigen Schluessels (eigene Repo-Schluessel oder
     ausdruecklich angegebener Fingerabdruck), Pruefsummen
  3. Checkmk-Pakete: SHA256 laut Manifest UND Herstellersignatur von Checkmk (wie jeder Download)
  4. OS-Staende: apt – signierte Release-Datei, Packages-Pruefsumme, SHA256 jedes Pakets; rpm – Signatur der
     repomd.xml und Herstellersignatur jedes Pakets. Danach als neuer Stand ins Test-Repo
  Ziel 'freigabe' (nur fuer Exporte des Freigabe-Repos): danach direkt freigeben (manuell, ohne Labortest).
"""
import bz2
import gzip
import hashlib
import json
import lzma
import os
import re
import shutil
import socket
import subprocess
import tarfile
import tempfile
from pathlib import Path

from . import VERSION, keys
from .common import now, stamp
from .keys import PROD, TEST
from .repo import DEB_RE, RPM_RE

FORMATS = {"tar": "w", "tar.gz": "w:gz"}
KEEP_EXPORTS = 5
NAME_RE = re.compile(r"^updatemanager-(freigabe|test)-[A-Za-z0-9._-]+\.tar(?:\.gz)?$")
FPR_RE = re.compile(r"^[0-9A-F]{40}$")


def export_dir(repo):
    return repo.root / "export"


def import_dir(repo):
    return repo.root / "import"


def list_exports(repo):
    d = export_dir(repo)
    if not d.exists():
        return []
    res = []
    for f in sorted(d.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
        if f.is_file() and NAME_RE.match(f.name):
            st = f.stat()
            res.append({"name": f.name, "size": st.st_size, "mtime": st.st_mtime,
                        "repo": NAME_RE.match(f.name).group(1)})
    return res


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


# ================================================================ apt-Metadaten
def release_sha256(release_text):
    """{pfad: (sha256, groesse)} aus dem SHA256-Abschnitt einer Release-Datei."""
    res, inside = {}, False
    for line in release_text.splitlines():
        if line.startswith("SHA256:"):
            inside = True
            continue
        if inside:
            if not line.startswith(" "):
                break
            parts = line.split()
            if len(parts) == 3:
                res[parts[2]] = (parts[0], int(parts[1]))
    return res


def _read_index(path):
    data = path.read_bytes()
    if path.suffix == ".gz":
        return gzip.decompress(data).decode(errors="replace")
    if path.suffix == ".bz2":
        return bz2.decompress(data).decode(errors="replace")
    if path.suffix == ".xz":
        return lzma.decompress(data).decode(errors="replace")
    return data.decode(errors="replace")


def packages_entries(text):
    """[(Filename, SHA256)] aus einer Packages-Datei."""
    res, cur = [], {}
    for line in text.splitlines() + [""]:
        if not line.strip():
            if cur.get("Filename"):
                res.append((cur["Filename"], cur.get("SHA256", "")))
            cur = {}
            continue
        if line[0] in " \t" or ":" not in line:
            continue
        k, _, v = line.partition(":")
        cur[k] = v.strip()
    return res


def apt_index_files(dist_dir, checks=None):
    """Packages-Dateien einer Distribution (je Architektur die beste vorhandene) – optional gegen die
    Pruefsummen aus der Release-Datei geprueft. Liefert [(pfad, text)] oder wirft ValueError."""
    dist_dir = Path(dist_dir)
    groups = {}
    for f in dist_dir.rglob("Packages*"):
        rel = str(f.relative_to(dist_dir))
        base = re.sub(r"\.(gz|bz2|xz)$", "", rel)
        groups.setdefault(base, []).append(f)
    out = []
    for base, files in sorted(groups.items()):
        files.sort(key=lambda f: ["", ".gz", ".bz2", ".xz"].index(f.suffix if f.suffix in (".gz", ".bz2", ".xz")
                                                                     else ""))
        f = files[0]
        rel = str(f.relative_to(dist_dir))
        if checks is not None:
            want = checks.get(rel)
            if not want:
                raise ValueError(f"{rel} steht nicht in der signierten Release-Datei")
            if sha256(f) != want[0]:
                raise ValueError(f"{rel}: Pruefsumme stimmt nicht mit der Release-Datei ueberein")
        out.append((f, _read_index(f)))
    return out


def apt_pool_files(prefix_dir, codename, checks=None):
    """Alle Paketdateien, die eine veroeffentlichte Distribution referenziert: [(relpfad, sha256)]."""
    res = {}
    for _, text in apt_index_files(Path(prefix_dir) / "dists" / codename, checks):
        for fn, sha in packages_entries(text):
            res[fn] = sha
    return sorted(res.items())


# ================================================================ Signaturen fremder Schluessel
def verify_signature(cfg, sig, data, key_files=(), extra_fprs=()):
    """Gueltige Signatur eines vertrauenswuerdigen Schluessels? Liefert (fpr|None, text).
    Vertraut wird den eigenen Repo-Schluesseln und ausdruecklich angegebenen Fingerabdruecken."""
    trusted = {f.upper() for f in [keys.fpr(cfg, PROD), keys.fpr(cfg, TEST), *extra_fprs] if f}
    with tempfile.TemporaryDirectory(prefix="umc-gpg-") as home:
        os.chmod(home, 0o700)
        env = dict(os.environ, GNUPGHOME=home)
        own = keys.export(cfg, [PROD, TEST], armor=False)
        blobs = [own] + [Path(k).read_bytes() for k in key_files if Path(k).is_file()]
        for b in blobs:
            if b:
                subprocess.run(["gpg", "--batch", "--import"], input=b, capture_output=True, env=env, timeout=60)
        r = subprocess.run(["gpg", "--batch", "--status-fd", "1", "--verify", str(sig), str(data)],
                           capture_output=True, env=env, timeout=600)
    out = r.stdout.decode(errors="replace")
    for ln in out.splitlines():
        parts = ln.split()
        if len(parts) >= 12 and parts[:2] == ["[GNUPG:]", "VALIDSIG"]:
            fpr = parts[11].upper()
            if r.returncode == 0 and fpr in trusted:
                return fpr, "gueltig"
            return None, f"signiert mit {fpr} – diesem Schluessel wird nicht vertraut"
    if "NO_PUBKEY" in out:
        return None, "Schluessel fehlt"
    return None, "Signatur ungueltig"


# ================================================================ Export
class Exporter:
    def __init__(self, repo):
        self.repo, self.cfg, self.log, self.dry = repo, repo.cfg, repo.log, repo.dry

    def _profiles(self, profile):
        if profile:
            p = self.repo.profile(profile)
            if not p:
                raise ValueError(f"Unbekanntes Betriebssystem-Profil: {profile}")
            return [p]
        return [p for p in self.cfg["os_profiles"].values() if p.get("enabled", True)]

    def collect(self, kind, profiles, only_checkmk):
        """Dateien fuer das Archiv: [(absoluter_pfad, pfad_im_repo)] und Daten fuer das Manifest."""
        from .release import data
        pub = self.repo.pub(kind)
        files, cmk, oss, sums = {}, [], [], []
        rel_data = data()

        def add(path, arc=None):
            path = Path(path)
            files[str(path)] = arc or str(path.relative_to(pub))

        def add_tree(d):
            d = Path(d)
            if d.is_dir():
                for f in sorted(d.rglob("*")):
                    if f.is_file() or f.is_symlink():
                        add(f)

        for p in profiles:
            if p["family"] == "apt":
                cdir = pub / "checkmk"
                if (cdir / "dists" / p["codename"]).exists():
                    add_tree(cdir / "dists" / p["codename"])
                    for fn, _ in apt_pool_files(cdir, p["codename"]):
                        if (cdir / fn).is_file():
                            add(cdir / fn)
                for f in (cdir / "dists" / p["codename"]).glob("*Release*"):
                    sums.append(f)
            else:
                add_tree(self.repo._cmk_rpm_dir(p, kind))
                sums += list(self.repo._cmk_rpm_dir(p, kind).glob("repodata/repomd.xml*"))
            for f in self.repo.published_checkmk_files(p, kind):
                m = (DEB_RE if p["family"] == "apt" else RPM_RE).match(f.name)
                if not m:
                    continue
                e = rel_data["checkmk"].get(f"{m[1]}:{m[2]}") or {}
                cmk.append({"edition": m[1], "version": m[2], "profile": p["id"], "file": files.get(str(f), ""),
                            "sha256": sha256(f), "status": e.get("status", "")})
                sums.append(f)
            if only_checkmk:
                continue
            cur = self.repo.current_snapshot(p, kind)
            if not cur:
                continue
            e = (rel_data["os"].get(p["id"]) or {}).get(cur) or {}
            oss.append({"profile": p["id"], "family": p["family"], "snapshot": cur, "status": e.get("status", ""),
                        "distro": p.get("distro"), "codename": p.get("codename")})
            if p["family"] == "apt":
                pdir = pub / p["distro"]
                add_tree(pdir / "dists" / p["codename"])
                sums += list((pdir / "dists" / p["codename"]).glob("*Release*"))
                for fn, _ in apt_pool_files(pdir, p["codename"]):
                    if (pdir / fn).is_file():
                        add(pdir / fn)
            else:
                base = pub / "rpm" / p["id"]
                add(base / "current")
                add_tree(base / "snapshots" / cur)
                sums += list((base / "snapshots" / cur).glob("*/repodata/repomd.xml*"))
        if kind == PROD:
            add_tree(pub / "freigaben")
            sums += [f for f in (pub / "freigaben").glob("*") if f.is_file()] if (pub / "freigaben").exists() else []
        if (pub / "repo-key.asc").exists():
            add(pub / "repo-key.asc")
        return files, cmk, oss, sums

    def export(self, kind=PROD, profile=None, only_checkmk=False, fmt="tar.gz", by=None):
        if fmt not in FORMATS:
            raise ValueError("Format: tar oder tar.gz")
        if not keys.fpr(self.cfg, kind):
            self.log.err("Repo-Schluessel fehlt – zuerst einen Repo-Sync ausfuehren")
            return None
        profiles = self._profiles(profile)
        label = {PROD: "Freigabe-Repo", TEST: "Test-Repo"}[kind]
        self.log.step(f"Export {label}" + (f" ({profile})" if profile else "") + (" – nur Checkmk" if only_checkmk else ""))
        files, cmk, oss, sums = self.collect(kind, profiles, only_checkmk)
        if not files:
            self.log.err("Nichts zu exportieren – ist das Repo schon veroeffentlicht?")
            return None
        host = re.sub(r"[^A-Za-z0-9.-]", "-", socket.gethostname())[:40]
        name = f"updatemanager-{kind}-{host}-{stamp()}" + (f"-{profile}" if profile else "") + \
            ("-checkmk" if only_checkmk else "")
        out = export_dir(self.repo) / f"{name}.{fmt}"
        if self.dry:
            self.log.info(f"[DRY-RUN] {len(files)} Dateien -> {out}")
            return out
        from .release import who
        manifest = {"format": 1, "program": f"updatemanager-checkmk {VERSION}", "created": now().isoformat(timespec="seconds"),
                    "by": by or who(), "host": socket.gethostname(), "repo": kind,
                    "profiles": [p["id"] for p in profiles], "only_checkmk": only_checkmk,
                    "key": {"fpr": keys.fpr(self.cfg, kind), "file": f"keys/repo-{kind}.asc"},
                    "checkmk": cmk, "os": oss, "files": len(files)}
        pub = self.repo.pub(kind)
        with tempfile.TemporaryDirectory(prefix="umc-export-") as tmp:
            t = Path(tmp)
            (t / "keys").mkdir()
            (t / "keys" / f"repo-{kind}.asc").write_text(keys.export(self.cfg, [kind]))
            try:
                (t / "keys" / "checkmk.asc").write_text(self.repo.checkmk_public_key())
            except Exception:
                pass
            (t / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
            lines = [f"{sha256(f)}  repo/{Path(f).relative_to(pub)}" for f in sorted({str(x) for x in sums})
                     if Path(f).is_file()]
            (t / "SHA256SUMS").write_text("\n".join(lines) + "\n")
            for f in ("manifest.json", "SHA256SUMS"):
                if not keys.sign_file(self.cfg, kind, t / f, self.log):
                    self.log.err(f"{f} konnte nicht signiert werden")
                    return None
            (t / "README.txt").write_text(_readme(manifest, label))
            out.parent.mkdir(parents=True, exist_ok=True)
            part = out.with_name(out.name + ".part")
            n = 0
            with tarfile.open(part, FORMATS[fmt]) as tar:
                for f in ("README.txt", "manifest.json", "manifest.json.asc", "SHA256SUMS", "SHA256SUMS.asc"):
                    tar.add(t / f, arcname=f"{name}/{f}")
                for f in sorted((t / "keys").iterdir()):
                    tar.add(f, arcname=f"{name}/keys/{f.name}")
                for src, arc in sorted(files.items(), key=lambda kv: kv[1]):
                    tar.add(src, arcname=f"{name}/repo/{arc}", recursive=False)
                    n += 1
            os.replace(part, out)
        self.log.ok(f"Export fertig: {out} ({out.stat().st_size / 1e6:.1f} MB, {n} Dateien, "
                    f"{len(cmk)} Checkmk-Paket(e), {len(oss)} OS-Stand/Staende)")
        self._prune()
        return out

    def _prune(self):
        old = list_exports(self.repo)[KEEP_EXPORTS:]
        for e in old:
            (export_dir(self.repo) / e["name"]).unlink(missing_ok=True)
            self.log.info(f"  alter Export entfernt: {e['name']}")


def _readme(m, label):
    cm = "\n".join(f"  Checkmk {c['version']} ({c['edition']}, {c['profile']})" for c in m["checkmk"]) or "  –"
    os_ = "\n".join(f"  {o['profile']}: Stand {o['snapshot']}" for o in m["os"]) or "  –"
    return f"""updatemanager-checkmk – Export des {label}
Erstellt {m['created']} von {m['by']} auf {m['host']} ({m['program']})
Signiert mit dem Schluessel {m['key']['fpr']}

Inhalt
{cm}
{os_}

Pruefen
  gpg --import keys/repo-{m['repo']}.asc
  gpg --verify manifest.json.asc manifest.json
  gpg --verify SHA256SUMS.asc SHA256SUMS && sha256sum -c SHA256SUMS
  Fingerabdruck mit dem Update-Server vergleichen (updatemanager-checkmk -> Menue 9 -> 1).

Importieren (auf einem Update-Server)
  updatemanager-checkmk repo-import DATEI [--repo freigabe] [--schluessel FINGERABDRUCK]
  Jedes Checkmk-Paket wird dabei erneut gegen die Signatur von Checkmk geprueft, jedes OS-Paket
  gegen die signierten Metadaten (bzw. die Herstellersignatur bei rpm).

Direkt nutzen
  Der Ordner repo/ ist ein fertiges Paket-Repository (apt/rpm) und laesst sich per Webserver ausliefern.
"""


# ================================================================ Import
def _safe_extract(archive, dest):
    with tarfile.open(archive, "r:*") as tar:
        members = tar.getmembers()
        for m in members:
            p = Path(m.name)
            if p.is_absolute() or ".." in p.parts or m.isdev():
                raise ValueError(f"Unzulaessiger Eintrag im Archiv: {m.name}")
            if m.issym() and (os.path.isabs(m.linkname) or ".." in Path(m.linkname).parts):
                raise ValueError(f"Unzulaessiger Verweis im Archiv: {m.name} -> {m.linkname}")
        try:
            tar.extractall(dest, members=members, filter="data")
        except TypeError:          # Python < 3.12 ohne Filter (Pruefung oben)
            tar.extractall(dest, members=members)
    tops = [d for d in Path(dest).iterdir() if d.is_dir()]
    if len(tops) != 1 or not (tops[0] / "manifest.json").is_file():
        raise ValueError("Kein Export von updatemanager-checkmk (manifest.json fehlt)")
    return tops[0]


class Importer:
    def __init__(self, repo):
        self.repo, self.cfg, self.log, self.dry = repo, repo.cfg, repo.log, repo.dry

    def run(self, archive, target=TEST, trust=None, comment=""):
        """Liefert True, wenn alles uebernommen wurde (Teilergebnisse stehen im Log)."""
        archive = Path(archive)
        if not archive.is_file():
            self.log.err(f"Datei nicht gefunden: {archive}")
            return False
        trust = (trust or "").replace(" ", "").upper()
        if trust and not FPR_RE.match(trust):
            self.log.err("Fingerabdruck: 40 Hex-Zeichen")
            return False
        label = {PROD: "Freigabe-Repo", TEST: "Test-Repo"}[target]
        self.log.step(f"Import {archive.name} -> {label}")
        work = import_dir(self.repo) / stamp()
        work.mkdir(parents=True, exist_ok=True)
        try:
            top = _safe_extract(archive, work)
            return self._import(top, target, [trust] if trust else [], comment or f"Import {archive.name}")
        except (ValueError, tarfile.TarError, OSError) as e:
            self.log.err(f"Import abgebrochen: {e}")
            return False
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _import(self, top, target, extra, comment):
        key_files = sorted((top / "keys").glob("repo-*.asc"))
        fpr, why = verify_signature(self.cfg, top / "manifest.json.asc", top / "manifest.json", key_files, extra)
        if not fpr:
            shown = ""
            for k in key_files:
                r = subprocess.run(["gpg", "--batch", "--with-colons", "--import-options", "show-only", "--import",
                                    str(k)], capture_output=True, timeout=60)
                fp = [ln.split(":")[9] for ln in r.stdout.decode(errors="replace").splitlines() if ln.startswith("fpr")]
                shown = fp[0] if fp else shown
            self.log.err(f"manifest.json: {why}. Vertrauen nur nach Abgleich des Fingerabdrucks mit dem "
                         f"exportierenden Server: --schluessel {shown or 'FINGERABDRUCK'}")
            return False
        self.log.ok(f"Manifest signiert von {fpr}")
        m = json.loads((top / "manifest.json").read_text())
        if target == PROD and m.get("repo") != PROD:
            self.log.err("Ein Export des Test-Repos kann nur ins Test-Repo importiert werden")
            return False
        sfpr, why = verify_signature(self.cfg, top / "SHA256SUMS.asc", top / "SHA256SUMS", key_files, extra)
        if sfpr != fpr:
            self.log.err(f"SHA256SUMS: {why}")
            return False
        for line in (top / "SHA256SUMS").read_text().splitlines():
            if not line.strip():
                continue
            want, _, rel = line.partition("  ")
            f = top / rel
            if not f.is_file() or sha256(f) != want:
                self.log.err(f"Pruefsumme falsch oder Datei fehlt: {rel}")
                return False
        self.log.ok("Pruefsummen der Checkmk-Pakete, Metadaten und Protokolle stimmen")
        ok = True
        tree = top / "repo"
        # ---- Checkmk
        for c in m.get("checkmk", []):
            p = self.repo.profile(c["profile"])
            if not p:
                self.log.warn(f"Checkmk {c['version']}: Betriebssystem {c['profile']} gibt es hier nicht – uebersprungen")
                continue
            f = tree / c["file"]
            if not f.is_file() or sha256(f) != c["sha256"]:
                self.log.err(f"Checkmk {c['version']} ({c['profile']}): Datei fehlt oder Pruefsumme falsch")
                ok = False
                continue
            res = self.repo.import_checkmk(f, p["id"], target, comment)
            ok = ok and res
        # ---- OS
        for o in m.get("os", []):
            p = self.repo.profile(o["profile"])
            if not p or p["family"] != o.get("family"):
                self.log.warn(f"OS-Stand {o['profile']}: Betriebssystem gibt es hier nicht – uebersprungen")
                continue
            snap = self._apt_stand(p, tree, extra, key_files) if p["family"] == "apt" else \
                self._rpm_stand(p, tree, o["snapshot"], extra, key_files)
            if not snap:
                ok = False
                continue
            if target == PROD:
                from .release import Releases
                ok = Releases(self.repo).release_os(p["id"], snap, comment=comment, mode="manuell",
                                                    allow_untested=True) and ok
        if ok:
            self.log.ok("Import vollstaendig")
        return ok

    def _apt_stand(self, p, tree, extra, key_files):
        pdir = tree / p["distro"]
        dist = pdir / "dists" / p["codename"]
        rel, sig = dist / "Release", dist / "Release.gpg"
        if not rel.is_file() or not sig.is_file():
            self.log.err(f"{p['id']}: Release-Datei fehlt")
            return None
        fpr, why = verify_signature(self.cfg, sig, rel, key_files, extra)
        if not fpr:
            self.log.err(f"{p['id']}: Release-Datei {why}")
            return None
        try:
            entries = apt_pool_files(pdir, p["codename"], release_sha256(rel.read_text()))
        except ValueError as e:
            self.log.err(f"{p['id']}: {e}")
            return None
        files = []
        for fn, want in entries:
            f = pdir / fn
            if not f.is_file() or not want or sha256(f) != want:
                self.log.err(f"{p['id']}: {fn} fehlt oder passt nicht zur signierten Paketliste – Stand verworfen")
                return None
            files.append(str(f))
        self.log.ok(f"  {p['id']}: {len(files)} Pakete passen zur signierten Paketliste")
        if self.dry:
            return "dry-run"
        st = stamp()
        tmp_repo, snap = f"import-{p['id']}-{st}", f"pub-{p['id']}-{st}"
        r = self.repo
        if r.aptly("repo", "create", f"-distribution={p['codename']}", "-component=main", tmp_repo, quiet=True)[0]:
            self.log.err(f"{p['id']}: aptly-Repo fuer den Import nicht anlegbar")
            return None
        try:
            for i in range(0, len(files), 400):
                if r.aptly("repo", "add", tmp_repo, *files[i:i + 400], quiet=True, timeout=3600)[0]:
                    self.log.err(f"{p['id']}: Pakete konnten nicht uebernommen werden")
                    return None
            if r.aptly("snapshot", "create", snap, "from", "repo", tmp_repo, quiet=True)[0]:
                self.log.err(f"{p['id']}: Stand konnte nicht angelegt werden")
                return None
        finally:
            r.aptly("repo", "drop", "-force", tmp_repo, quiet=True)
        return self._publish(p, snap)

    def _rpm_stand(self, p, tree, snap_name, extra, key_files):
        src = tree / "rpm" / p["id"] / "snapshots" / snap_name
        if not src.is_dir():
            self.log.err(f"{p['id']}: Stand {snap_name} fehlt im Archiv")
            return None
        for md in src.glob("*/repodata/repomd.xml"):
            fpr, why = verify_signature(self.cfg, Path(f"{md}.asc"), md, key_files, extra)
            if not fpr:
                self.log.err(f"{p['id']}: {md.relative_to(src)} {why}")
                return None
        good, _ = self.repo.verify_rpm_mirror(p, [src], full=True, cache_name=f"import-{p['id']}")
        if not good:
            self.log.err(f"{p['id']}: Pakete ohne gueltige Herstellersignatur – Stand verworfen")
            return None
        if self.dry:
            return "dry-run"
        st = stamp()
        dest = self.repo.pub(TEST) / "rpm" / p["id"] / "snapshots" / st
        dest.parent.mkdir(parents=True, exist_ok=True)
        from .common import run
        if run(["cp", "-al", str(src), str(dest)], self.log, quiet=True)[0]:     # Hardlinks: kein doppelter Platz
            shutil.rmtree(dest, ignore_errors=True)
            shutil.copytree(src, dest, symlinks=True)
        for asc in dest.glob("*/repodata/repomd.xml.asc"):
            asc.unlink()
        if not self.repo._sign_repomd(dest, TEST):
            return None
        return self._publish(p, st)

    def _publish(self, p, snap):
        if not self.repo.publish_os(p, snap, TEST):
            return None
        from .release import register_os
        self.repo.new_os.append((p["id"], snap))
        register_os(self.repo, p["id"], snap)
        self.repo.remember_snapshots()
        self.log.ok(f"  {p['id']}: Stand {snap} im Test-Repo")
        return snap
