"""Offline-Repository: OS-Spiegel je Betriebssystem (aptly / reposync) und Checkmk-Pakete.

Zwei Repos (ab 0.4.7):
  Repo 1 – Test       <root>/aptly/public/test/   neue Staende aus dem taeglichen Sync, Test-Schluessel,
                                                  per nginx nur auf repo.test_listen_port (Labor, Kanal "Sofort")
  Repo 2 – Freigabe   <root>/aptly/public/        nur freigegebene Staende, Freigabe-Schluessel,
                                                  per nginx auf repo.listen_port (alle Kunden und der Master)
Aufbau je Repo (unter dem jeweiligen public-Verzeichnis):
  /<distro>/dists/<codename>/...          apt-Spiegel (Ubuntu, Debian) – aptly, Snapshots
  /checkmk/dists/<codename>/...           Checkmk-Pakete fuer apt-Systeme – aptly
  /rpm/<profil>/current/<repo>/           rpm-Spiegel (EL, SUSE) – Hardlink-Snapshots, 'current' = Symlink
  /rpm/<profil>/checkmk/                  Checkmk-Pakete fuer rpm-Systeme – createrepo_c, signiert
  /freigaben/                             signierte Freigabe-Protokolle (nur Repo 2)

Herstellersignatur (Pflicht, nicht abschaltbar):
  - Checkmk-Pakete werden in <root>/quarantaene geladen und erst nach gueltiger Signatur
    in die Ablage <root>/checkmk/<profil>/ uebernommen. Der Bestand und die veroeffentlichten
    Kopien werden bei jedem Repo-Sync und vor jedem Rollout erneut geprueft.
  - rpm-Spiegel: jedes Paket wird gegen die Schluessel des Herstellers geprueft (rpmkeys).
  - apt-Spiegel: aptly prueft die signierte Release-Datei der Distribution und die Pruefsummen.
  Abgelehnte Dateien landen in <root>/quarantaene/abgelehnt/ und werden gemeldet.
"""
import base64
import hashlib
import json
import os
import re
import shutil
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import keys
from .common import (HOME, STATE_DIR, dim, expand, load_state, now, run, stamp,
                     update_state, vbase, vfmt, vparse)
from .keys import PROD, TEST
from .osprofiles import checkmk_file_fallback, checkmk_file_regex

PKG_DIR = STATE_DIR / "pakete"
DL_BASE = os.environ.get("UMC_DL_BASE", "https://download.checkmk.com/checkmk")
STAMP_RE = r"(\d{8}-\d{4,6})"
KEEP_REJECTED = 5                   # so viele abgelehnte Dateien bleiben zur Untersuchung liegen
EMPTY = "leer"          # Name des leeren Stands in Repo 1 (rpm: Verzeichnis, apt: Snapshot leer-<profil>)
DEB_RE = re.compile(r"^check-mk-([a-z]+)-(\d+\.\d+\.\d+(?:p\d+)?)_0\.([a-z0-9]+)_amd64\.deb$")
RPM_RE = re.compile(r"^check-mk-([a-z]+)-(\d+\.\d+\.\d+(?:p\d+)?)-([a-z0-9]+)-\d+\.x86_64\.rpm$")


def inventory():
    return load_state().get("inventory", {})


class Repo:
    def __init__(self, cfg, log, dry_run=False):
        self.cfg, self.log, self.dry = cfg, log, dry_run
        self.r = cfg["repo"]
        self._index_cache = {}
        self.read_timeout = None        # Weboberflaeche: lesende aptly-Aufrufe begrenzen
        self.sig_failures = []          # abgelehnte Pakete dieses Laufs (fuer die Meldung)
        self.new_os = []                # neue Staende in Repo 1: [(profil, stand)]
        self.new_checkmk = []           # neu geladene Checkmk-Versionen: [(edition, version)]
        self._sig_memo = {}             # (pfad, groesse, mtime) -> (ok, info), nur innerhalb eines Laufs
        self._sig_lock = threading.Lock()
        self._pub_lock = threading.Lock()
        self._cmk_verifier = None

    # ============================================================ Pfade / Werkzeuge
    @property
    def root(self):
        return Path(expand(self.r["root"]))

    @property
    def cmk_dir(self):
        return self.root / "checkmk"

    @property
    def public_dir(self):
        return self.root / "aptly" / "public"

    def pub(self, kind=PROD):
        """public-Verzeichnis eines Repos (Freigabe = Wurzel, Test = Unterordner test/)."""
        return self.public_dir if kind == PROD else self.public_dir / "test"

    @staticmethod
    def prefix(kind, base):
        """aptly-Veröffentlichungspfad eines Repos ('ubuntu' bzw. 'test/ubuntu')."""
        return base if kind == PROD else f"test/{base}"

    @property
    def quarantine_dir(self):
        return self.root / "quarantaene"

    @property
    def rejected_dir(self):
        return self.quarantine_dir / "abgelehnt"

    @property
    def aptly_conf(self):
        return HOME / "conf" / "aptly.conf"

    def write_aptly_conf(self):
        self.aptly_conf.parent.mkdir(parents=True, exist_ok=True)
        self.aptly_conf.write_text(json.dumps({
            "rootDir": str(self.root / "aptly"),
            "architectures": ["amd64"],
            "downloadConcurrency": 4,
        }, indent=2) + "\n")

    def aptly(self, *args, mutating=True, quiet=False, on_line=None, timeout=None):
        if not self.aptly_conf.exists():
            self.write_aptly_conf()
        if timeout is None and not mutating:
            timeout = self.read_timeout
        return run(["aptly", f"-config={self.aptly_conf}", *args], self.log,
                   mutating=mutating, dry_run=self.dry, quiet=quiet, prefix="  ", on_line=on_line, timeout=timeout)

    def _gpg(self, kind=PROD):
        return keys.aptly_args(self.cfg, kind)

    def _progress(self, pattern=r"Success downloading \S+\.deb"):
        """Fortschrittsanzeige statt tausender Einzelzeilen."""
        st = {"n": 0, "total": 0}

        def cb(line):
            m = re.search(r"Download queue: (\d+) items \(([^)]*)\)", line)
            if m:
                st["total"] = int(m.group(1))
                self.log.info(f"  {m.group(1)} Pakete zu laden ({m.group(2)})")
            elif re.search(pattern, line):
                st["n"] += 1
                step = max(25, st["total"] // 10) if st["total"] else 100
                if st["n"] % step == 0:
                    self.log.info(f"  ... {st['n']}" + (f"/{st['total']}" if st["total"] else "") + " geladen")
        return cb

    # ============================================================ Profile
    def profiles(self, only_used=True):
        """Aktive OS-Profile; standardmäßig nur die, die ein erfasstes System nutzt."""
        profs = [p for p in self.cfg["os_profiles"].values() if p.get("enabled", True)]
        if not only_used:
            return profs
        used = {i.get("profile") for i in inventory().values()}
        if not used:
            return profs
        # Ziel eines OS-Upgrades: wird gespiegelt, solange es Systeme mit dem alten OS gibt
        return [p for p in profs if p["id"] in used or p.get("upgrade_from") in used]

    def profile(self, pid):
        return self.cfg["os_profiles"].get(pid)

    def hosts_of(self, pid):
        return [n for n, i in inventory().items() if i.get("profile") == pid]

    # ============================================================ Paketlisten
    def refresh_package_lists(self, remote, targets):
        """Installierte Pakete jedes Systems (Grundlage für den apt-Filter)."""
        PKG_DIR.mkdir(parents=True, exist_ok=True)
        ok = True
        cmd = ("if command -v dpkg-query >/dev/null 2>&1; then dpkg-query -W -f='${Package}\\n'; "
               "else rpm -qa --qf '%{NAME}\\n'; fi")
        for t in targets:
            rc, out = remote.out(t, cmd, timeout=120)
            if rc != 0 or not out:
                self.log.err(f"  {t['name']}: Paketliste nicht abrufbar")
                ok = False
                continue
            names = sorted(set(out.split()))
            (PKG_DIR / f"{t['name']}.txt").write_text("\n".join(names) + "\n")
            self.log.ok(f"  {t['name']}: {len(names)} Pakete")
        return ok

    def package_names(self, p):
        names = set()
        hosts = self.hosts_of(p["id"])
        if p.get("upgrade_from"):          # Ziel eines OS-Upgrades: Pakete der Systeme mit dem alten OS
            hosts += self.hosts_of(p["upgrade_from"])
        files = [PKG_DIR / f"{h}.txt" for h in hosts]
        files.append(PKG_DIR / "import.txt")           # Uebernahme aus der Skript-Variante
        for f in files:
            if f.exists():
                names.update(x.strip() for x in f.read_text().splitlines() if x.strip() and not x.startswith("#"))
        names.update(self.checkmk_deps(p))
        return names

    def checkmk_deps(self, p):
        deps = set()
        for deb in (self.cmk_dir / p["id"]).glob("*.deb"):
            rc, out = run(["dpkg-deb", "-f", str(deb), "Depends"], mutating=False, quiet=True)
            if rc:
                continue
            for part in out.replace("\n", " ").split(","):
                for alt in part.split("|"):
                    n = alt.strip().split(" ")[0].split(":")[0].strip()
                    if n:
                        deps.add(n)
        return deps

    def build_filter(self, p):
        if self.r.get("filter_mode") == "full":
            return ""
        return " | ".join(sorted(self.package_names(p)))

    # ============================================================ Gesamt-Sync
    def sync(self):
        profs = self.profiles()
        if not profs:
            self.log.err("Keine Betriebssysteme bekannt – zuerst 'Systeme erfassen' (Menü 5 -> 1 -> 2).")
            return False
        ok = True
        for p in profs:
            self.log.step(f"Spiegel {p['label']} ({p['id']})")
            try:
                good = self.sync_apt(p) if p["family"] == "apt" else self.sync_rpm(p)
            except Exception as e:      # ein Profil darf die anderen nicht aufhalten
                self.log.err(f"{p['id']}: unerwarteter Fehler: {e}")
                good = False
            ok = good and ok
            self.ensure_checkmk_repo(p)
        self.export_key()
        if self.aptly_conf.exists() or self.dry:
            self.aptly("db", "cleanup", quiet=True)
        self.remember_snapshots()
        if ok and not self.dry:
            update_state(lambda s: s.update({"last_sync": {"time": now().isoformat(timespec="seconds"),
                                                           "profiles": [p["id"] for p in profs]}}))
        return ok

    # ============================================================ apt (aptly)
    def mirror_exists(self, name):
        return self.aptly("mirror", "show", name, mutating=False, quiet=True)[0] == 0

    def sync_apt(self, p):
        filt = self.build_filter(p)
        if self.r.get("filter_mode") != "full" and not filt:
            self.log.err(f"{p['id']}: keine Paketlisten – zuerst 'Systeme erfassen'.")
            return False
        if not p.get("mirrors"):
            self.log.err(f"{p['id']}: keine Spiegel-Adressen eingetragen")
            return False
        fhash = hashlib.sha1(filt.encode()).hexdigest()
        known = load_state().get("mirror_filter", {})
        ts = stamp()
        sources, done = [], {}
        retries = max(1, int(self.r["sync_retries"]))
        for m in p["mirrors"]:
            name = f"{p['distro']}-{m['dist']}"
            fargs = [f"-filter={filt}", "-filter-with-deps"] if filt else []
            if not self.mirror_exists(name):
                self.log.info(f"Mirror {name} anlegen")
                if self.aptly("mirror", "create", "-architectures=amd64", *fargs, name,
                              m["url"], m["dist"], *m.get("components", ["main"]))[0]:
                    self.log.err(f"Mirror {name} konnte nicht angelegt werden (Signaturschlüssel importiert?)")
                    return False
            elif known.get(name) != fhash:
                self.log.info(f"Paketfilter für {name} aktualisieren")
                if self.aptly("mirror", "edit", *(fargs or ["-filter="]), name)[0]:
                    return False
            for attempt in range(1, retries + 1):
                self.log.info(f"Mirror {name} aktualisieren (Versuch {attempt}/{retries})")
                rc, out = self.aptly("mirror", "update", name, quiet=True, on_line=self._progress(),
                                     timeout=int(self.r.get("sync_timeout_min", 240)) * 60)
                if rc == -9:
                    out += f"\nAbgebrochen: Zeitlimit von {self.r.get('sync_timeout_min', 240)} Minuten überschritten"
                if rc == 0:
                    n_new = len(re.findall(r"Success downloading \S+\.deb", out))
                    self.log.info(f"  {name}: {n_new} Pakete neu geladen")
                    break
                for line in out.strip().splitlines()[-8:]:
                    self.log.info(f"  {line}")
                if attempt < retries:
                    self.log.warn(f"Fehlgeschlagen – neuer Versuch in {self.r['sync_retry_wait_s']} s")
                    if not self.dry:
                        time.sleep(int(self.r["sync_retry_wait_s"]))
            else:
                self.log.err(f"Mirror {name} konnte nicht aktualisiert werden")
                return False
            snap = f"src-{name}-{ts}"
            if self.aptly("snapshot", "create", snap, "from", "mirror", name)[0]:
                return False
            sources.append(snap)
            done[name] = fhash
        merged = f"pub-{p['id']}-{ts}"
        if self.aptly("snapshot", "merge", "-latest", merged, *sources)[0]:
            return False
        cur = self.current_snapshot(p, TEST) or self.current_snapshot(p, PROD)
        if cur and not self.dry:
            rc, out = self.aptly("snapshot", "diff", cur, merged, mutating=False, quiet=True, timeout=600)
            if rc == 0 and "identical" in out:
                for n in [merged] + sources:
                    self.aptly("snapshot", "drop", n, quiet=True)
                if not self.dry:
                    update_state(lambda s: s.setdefault("mirror_filter", {}).update(done))
                self.log.ok(f"{p['id']}: keine neuen Pakete – Stand {cur} bleibt")
                return True
        if not self.publish_snapshot(p, merged, TEST):
            return False
        if not self.dry:
            update_state(lambda s: s.setdefault("mirror_filter", {}).update(done))
        self.new_os.append((p["id"], merged))
        from .release import register_os
        register_os(self, p["id"], merged)
        self.log.ok(f"{p['id']}: neuer Stand in Repo 1 ({merged})")
        return True

    def published(self):
        rc, out = self.aptly("publish", "list", "-raw", mutating=False, quiet=True)
        if rc:
            return set()
        return {tuple(x.split()[:2]) for x in out.splitlines() if len(x.split()) >= 2}

    def publish_snapshot(self, p, snap, kind=PROD):
        """apt: Stand im Test- oder Freigabe-Repo veröffentlichen (mit dem Schlüssel dieses Repos)."""
        prefix = self.prefix(kind, p["distro"])
        with self._pub_lock:
            if (prefix, p["codename"]) in self.published():
                rc, _ = self.aptly("publish", "switch", *self._gpg(kind), p["codename"], prefix, snap)
            else:
                rc, _ = self.aptly("publish", "snapshot", *self._gpg(kind), f"-distribution={p['codename']}",
                                   "-component=main", snap, prefix)
        if rc:
            self.log.err(f"Veröffentlichen fehlgeschlagen ({prefix} {snap})")
        return rc == 0

    def _snap_stamp(self, p, name):
        for pat in (rf"^pub-{re.escape(p['id'])}-{STAMP_RE}$", rf"^{re.escape(p['distro'])}-{STAMP_RE}$"):
            m = re.match(pat, name)
            if m:
                return m.group(1)
        return None

    def snapshot_time(self, p, name):
        """Zeitstempel eines Stands (aus dem Namen), z. B. 20261214-053012."""
        return self._snap_stamp(p, name) if p["family"] == "apt" else name

    def snapshots(self, p, kind=TEST):
        """Stände eines Profils, älteste zuerst. apt: alle aptly-Stände (beide Repos teilen sie);
        rpm: die Stände im Verzeichnis des Repos."""
        if p["family"] != "apt":
            d = self.pub(kind) / "rpm" / p["id"] / "snapshots"
            return sorted(x.name for x in d.iterdir() if x.name != EMPTY) if d.exists() else []
        rc, out = self.aptly("snapshot", "list", "-raw", mutating=False, quiet=True)
        names = [n for n in out.split() if self._snap_stamp(p, n)] if rc == 0 else []
        return sorted(names, key=lambda n: self._snap_stamp(p, n))

    def remember_snapshots(self):
        """Repo-Stände für die Weboberfläche merken (dort ohne aptly-Aufruf anzeigbar)."""
        if self.dry:
            return
        data = {}
        for p in self.cfg["os_profiles"].values():
            try:
                data[p["id"]] = {"snapshots": self.snapshots(p, TEST), "current": self.current_snapshot(p, PROD),
                                 "test_current": self.current_snapshot(p, TEST)}
            except Exception:
                continue
        update_state(lambda s: s.update({"repo_snapshots": {"time": now().isoformat(timespec="seconds"), **data}}))

    def current_snapshot(self, p, kind=PROD):
        """Veröffentlichter Stand eines Repos – None, wenn nichts oder der leere Stand veröffentlicht ist."""
        return self.published_snapshot(p, kind) or None

    def published_snapshot(self, p, kind=PROD):
        """Veröffentlichter Stand: Name, '' (leer bzw. nichts veröffentlicht) oder None (gerade nicht lesbar,
        z. B. weil aptly durch einen laufenden Sync belegt ist)."""
        if p["family"] != "apt":
            cur = self.pub(kind) / "rpm" / p["id"] / "current"
            name = os.readlink(cur).split("/")[-1] if cur.is_symlink() else ""
            return "" if name == EMPTY else name
        rc, out = self.aptly("publish", "show", p["codename"], self.prefix(kind, p["distro"]),
                             mutating=False, quiet=True)
        if rc != 0:
            low = (out or "").lower()
            return "" if "published repo" in low and "not found" in low else None
        m = re.search(r"main:\s+(\S+)", out)
        if not m:
            return None
        return "" if m.group(1).startswith(f"{EMPTY}-") else m.group(1)

    def publish_empty(self, p, kind=TEST):
        """Leeren Stand veröffentlichen: Repo 1 enthält nach einer Freigabe nichts mehr für dieses
        Betriebssystem. Die Paketquellen der Systeme bleiben gültig (signierte, leere Paketliste)."""
        if self.dry:
            self.log.info(dim(f"[DRY-RUN] {p['id']}: Repo {'1' if kind == TEST else '2'} ohne Stand"))
            return True
        if p["family"] == "apt":
            name = f"{EMPTY}-{p['id']}"
            prefix = self.prefix(kind, p["distro"])
            with self._pub_lock:
                if self.aptly("snapshot", "show", name, mutating=False, quiet=True)[0] != 0:
                    if self.aptly("repo", "show", name, mutating=False, quiet=True)[0] != 0 and \
                            self.aptly("repo", "create", f"-distribution={p['codename']}", "-component=main", name,
                                       quiet=True)[0]:
                        return False
                    if self.aptly("snapshot", "create", name, "from", "repo", name, quiet=True)[0]:
                        return False
                if (prefix, p["codename"]) in self.published():
                    rc, _ = self.aptly("publish", "switch", *self._gpg(kind), p["codename"], prefix, name, quiet=True)
                else:
                    rc, _ = self.aptly("publish", "snapshot", *self._gpg(kind), "-architectures=amd64",
                                       f"-distribution={p['codename']}", "-component=main", name, prefix, quiet=True)
            if rc:
                self.log.err(f"{p['id']}: leerer Stand konnte nicht veröffentlicht werden")
            ok = rc == 0
        else:
            d = self.pub(kind) / "rpm" / p["id"] / "snapshots" / EMPTY
            names = [r["name"] for r in p.get("repos", []) if r.get("enabled", True)] or ["leer"]
            for n in names:
                rd = d / n
                if not (rd / "repodata" / "repomd.xml").exists():
                    rd.mkdir(parents=True, exist_ok=True)
                    if not shutil.which("createrepo_c") or run(["createrepo_c", "-q", str(rd)], self.log)[0]:
                        self.log.err(f"{p['id']}: leeres Repo konnte nicht angelegt werden (createrepo_c?)")
                        return False
            if not self._sign_repomd(d, kind):
                return False
            ok = self._rpm_switch(p, EMPTY, kind)
        self.remember_snapshots()
        return ok

    def snapshot_packages(self, p, snap):
        """apt: {paket: version} eines Stands (aus aptly) – Grundlage zum Zurücksetzen des Labors."""
        rc, out = self.aptly("snapshot", "show", "-with-packages", snap, mutating=False, quiet=True, timeout=600)
        res = {}
        for line in out.splitlines() if rc == 0 else []:
            m = re.match(r"^\s+([a-z0-9][a-z0-9+.-]*)_([^_\s]+)_(amd64|all)\s*$", line)
            if m:
                res[m.group(1)] = m.group(2)
        return res

    def publish_os(self, p, snap, kind):
        """Einen Stand im Test- oder Freigabe-Repo veröffentlichen."""
        if p["family"] == "apt":
            return self.publish_snapshot(p, snap, kind)
        if kind == PROD and not self.dry:
            src = self.pub(TEST) / "rpm" / p["id"] / "snapshots" / snap
            dest = self.pub(PROD) / "rpm" / p["id"] / "snapshots" / snap
            if not dest.exists():
                if not src.exists():
                    self.log.err(f"{p['id']}: Stand {snap} gibt es nicht in Repo 1")
                    return False
                dest.parent.mkdir(parents=True, exist_ok=True)
                if run(["cp", "-al", str(src), str(dest)], self.log)[0]:
                    self.log.err("Stand konnte nicht in Repo 2 kopiert werden")
                    return False
                self._sign_repomd(dest, PROD)
        return self._rpm_switch(p, snap, kind)

    def rollback(self, p, snap):
        """Freigabe-Repo auf einen früheren Stand setzen."""
        self.log.info(f"{p['id']}: veröffentliche Stand {snap} in Repo 2")
        ok = self.publish_os(p, snap, PROD)
        self.remember_snapshots()
        return ok

    def drop_os_snapshot(self, p, snap, kind):
        """Einen Stand löschen. apt: nur wenn er in keinem Repo mehr veröffentlicht ist (aptly teilt Stände)."""
        if self.dry:
            self.log.info(dim(f"[DRY-RUN] {p['id']}: Stand {snap} ({kind}) löschen"))
            return True
        if p["family"] != "apt":
            if snap == self.current_snapshot(p, kind):
                return False
            shutil.rmtree(self.pub(kind) / "rpm" / p["id"] / "snapshots" / snap, ignore_errors=True)
            return True
        if snap in (self.current_snapshot(p, TEST), self.current_snapshot(p, PROD)):
            return False
        if self.aptly("snapshot", "drop", snap, quiet=True)[0]:
            return False
        st = self._snap_stamp(p, snap)
        rc, out = self.aptly("snapshot", "list", "-raw", mutating=False, quiet=True)
        for n in out.split() if rc == 0 else []:
            for m in p.get("mirrors", []):
                if re.match(rf"^(?:src-)?{re.escape(p['distro'] + '-' + m['dist'])}-{re.escape(st or '')}$", n):
                    self.aptly("snapshot", "drop", n, quiet=True)
        return True

    def cleanup_snapshots(self, p, keep=None):
        """Alte Stände nach den Aufbewahrungsregeln beider Repos entfernen (siehe release.cleanup)."""
        from .release import Releases
        return Releases(self).cleanup_os(p)

    # ============================================================ rpm (reposync)
    def _rpm_paths(self, p, kind=TEST):
        base = self.root / "rpm-mirror" / p["id"]
        pub = self.pub(kind) / "rpm" / p["id"]
        return base, pub

    def _sign_repomd(self, snapdir, kind):
        """repomd.xml jedes Repos in einem Stand mit dem Schlüssel des Repos signieren (repomd.xml.asc).
        Die Datei ist per Hardlink mit anderen Ständen geteilt – darum vorher die Verknüpfung lösen."""
        if self.dry or not keys.fpr(self.cfg, kind):
            return True
        ok = True
        for md in Path(snapdir).glob("*/repodata/repomd.xml"):
            Path(f"{md}.asc").unlink(missing_ok=True)
            ok = keys.sign_file(self.cfg, kind, md, self.log) and ok
        if not ok:
            self.log.err(f"repomd.xml in {snapdir} konnte nicht signiert werden")
        return ok

    def sync_rpm(self, p):
        repos = [r for r in p.get("repos", []) if r.get("enabled", True) and r.get("url")]
        if not repos:
            self.log.err(f"{p['id']}: keine Repo-URLs – im Menü 5 -> 1 -> 7 (Betriebssysteme) eintragen. {p.get('note', '')}")
            return False
        if not shutil.which("dnf") and not self.dry:
            self.log.err("dnf fehlt auf dem Update-Server – Menü 5 -> 5 -> 2 (RPM-Werkzeuge installieren)")
            return False
        base, pub = self._rpm_paths(p)
        conf = base / "dnf.conf"
        if not self.dry:
            base.mkdir(parents=True, exist_ok=True)
            lines = ["[main]", "reposdir=/dev/null", "gpgcheck=0", f"cachedir={base / '.cache'}",
                     "keepcache=0", "skip_if_unavailable=False", ""]
            for r in repos:
                lines += [f"[{r['name']}]", f"name={r['name']}", f"baseurl={r['url']}", "enabled=1", ""]
            conf.write_text("\n".join(lines))
        retries = max(1, int(self.r["sync_retries"]))
        rel = (p.get("version") or "").split(".")[0] or "9"
        for r in repos:
            for attempt in range(1, retries + 1):
                self.log.info(f"Repo {r['name']} spiegeln (Versuch {attempt}/{retries})")
                rc, out = run(["dnf", "-c", str(conf), f"--releasever={rel}", "-q", "reposync",
                               f"--repoid={r['name']}", "--download-metadata", "--newest-only", "--delete",
                               "--norepopath", f"--download-path={base / r['name']}"],
                              self.log, dry_run=self.dry, quiet=True,
                              timeout=int(self.r.get("sync_timeout_min", 240)) * 60)
                if rc == 0:
                    break
                for line in out.strip().splitlines()[-8:]:
                    self.log.info(f"  {line}")
                if attempt < retries and not self.dry:
                    time.sleep(int(self.r["sync_retry_wait_s"]))
            else:
                self.log.err(f"{p['id']}/{r['name']}: Spiegeln fehlgeschlagen")
                return False
        ok, _ = self.verify_rpm_mirror(p, [base / r["name"] for r in repos])
        if not ok:
            self.log.err(f"{p['id']}: neuer Stand wird NICHT veröffentlicht – der bisherige bleibt aktiv")
            return False
        ts = stamp()
        cur, cur_dir = self.current_snapshot(p, TEST), pub
        if not cur:                                    # Repo 1 leer: mit dem freigegebenen Stand vergleichen
            cur, cur_dir = self.current_snapshot(p, PROD), self.pub(PROD) / "rpm" / p["id"]
        if cur and not self.dry:
            def listing(root):
                return {(str(f.relative_to(root)), f.stat().st_size) for f in Path(root).rglob("*.rpm")}
            if listing(cur_dir / "snapshots" / cur) == {(str(Path(r["name"]) / f.relative_to(base / r["name"])),
                                                     f.stat().st_size) for r in repos
                                                    for f in (base / r["name"]).rglob("*.rpm")}:
                self.log.ok(f"{p['id']}: keine neuen Pakete – Stand {cur} bleibt")
                return True
        if not self.dry:
            dest = pub / "snapshots" / ts
            dest.mkdir(parents=True, exist_ok=True)
            for r in repos:
                if run(["cp", "-al", str(base / r["name"]), str(dest / r["name"])], self.log)[0]:
                    self.log.err("Snapshot konnte nicht angelegt werden")
                    return False
            if not self._sign_repomd(dest, TEST):
                return False
        if not self._rpm_switch(p, ts, TEST):
            return False
        self.new_os.append((p["id"], ts))
        from .release import register_os
        register_os(self, p["id"], ts)
        self.log.ok(f"{p['id']}: neuer Stand in Repo 1 ({ts})")
        return True

    def verify_rpm_mirror(self, p, dirs, full=False, cache_name=None):
        """Jedes rpm-Paket gegen die Schlüssel des Herstellers prüfen. Liefert (ok, anzahl_abgelehnt).

        Bereits geprüfte, unveränderte Dateien (Name, Größe, Zeit) werden übersprungen; spätestens nach
        'repo.full_verify_days' Tagen und mit full=True wird alles erneut geprüft. Ungültige Pakete werden
        aussortiert; der Spiegel gilt dann als fehlgeschlagen (fail closed).
        """
        from . import rpmsig
        if self.dry:
            self.log.info(dim(f"[DRY-RUN] {p['id']}: Herstellersignaturen prüfen"))
            return True, 0
        try:
            keys = rpmsig.ensure_keys(p, self.log)
            verifier = rpmsig.RpmVerifier(keys)
        except rpmsig.VendorKeyError as e:
            self.log.err(f"{p['id']}: Signaturprüfung nicht möglich – {e}")
            if "unbekannter Fingerabdruck" in str(e):     # Schluessel einer bekannten Quelle hat sich geaendert
                self.sig_failures.append({"time": now().isoformat(timespec="seconds"),
                                          "what": f"Herstellerschlüssel {p['id']}", "file": "-", "reason": str(e)})
            return False, 0
        cache_file = STATE_DIR / "sigcache" / f"{cache_name or p['id']}.json"
        try:
            cache = json.loads(cache_file.read_text())
        except (OSError, ValueError):
            cache = {}
        last_full = cache.get("full")
        max_age = int(self.r.get("full_verify_days", 7)) * 86400
        if not full and last_full:
            try:
                import datetime as _dt
                full = (now() - _dt.datetime.fromisoformat(last_full)).total_seconds() > max_age
            except ValueError:
                full = True
        elif not last_full:
            full = True
        known = {} if full else cache.get("ok", {})
        files, todo = {}, []
        for d in dirs:
            for f in Path(d).rglob("*.rpm"):
                st = f.stat()
                files[str(f)] = [st.st_size, st.st_mtime_ns]
                if known.get(str(f)) != files[str(f)]:
                    todo.append(f)
        self.log.info(f"  {p['id']}: prüfe {len(todo)} von {len(files)} Paketen gegen die Herstellersignatur"
                      + (" (vollständig)" if full else ""))
        with verifier:
            res = verifier.check(todo) if todo else {}
        bad = [(f, txt) for f, (good, txt) in res.items() if not good]
        for f, txt in bad:
            self.reject(f, txt, f"rpm-Spiegel {p['id']}")
            files.pop(f, None)
        okmap = {f: v for f, v in files.items() if f not in res or res[f][0]}
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps({"full": now().isoformat(timespec="seconds") if full else last_full,
                                          "ok": okmap}))
        if bad:
            self.log.err(f"{p['id']}: {len(bad)} Paket(e) ohne gültige Herstellersignatur aussortiert")
            return False, len(bad)
        self.log.ok(f"  {p['id']}: alle Pakete mit gültiger Herstellersignatur")
        return True, 0

    def verify_all(self):
        """Alles prüfen (Befehl verify-repo): Checkmk-Pakete und die veröffentlichten rpm-Stände.
        Liefert die Anzahl der Probleme."""
        n = self.verify_store()
        bad = 1 if n < 0 else n
        for p in self.profiles(only_used=False):
            if p["family"] == "apt":
                continue
            for kind in (TEST, PROD):
                cur = self.pub(kind) / "rpm" / p["id"] / "current"
                if not cur.exists():
                    continue
                self.log.step(f"rpm-Stand {p['id']} im {kind}-Repo ({self.current_snapshot(p, kind)})")
                ok, n = self.verify_rpm_mirror(p, [cur.resolve()], full=True,
                                               cache_name=f"{p['id']}-{kind}-veröffentlicht")
                bad += n if n else (0 if ok else 1)
                if n:   # Spiegel-Dateien teilen sich die Daten mit dem Stand: beim naechsten Sync alles neu pruefen
                    (STATE_DIR / "sigcache" / f"{p['id']}.json").unlink(missing_ok=True)
        if bad:
            self.log.err(f"{bad} Problem(e) bei der Signaturprüfung")
        else:
            self.log.ok("Alle geprüften Pakete haben eine gültige Herstellersignatur")
        return bad

    def _rpm_switch(self, p, ts, kind=TEST):
        _, pub = self._rpm_paths(p, kind)
        if self.dry:
            self.log.info(dim(f"[DRY-RUN] {pub}/current -> snapshots/{ts}"))
            return True
        if not (pub / "snapshots" / ts).exists():
            self.log.err(f"Stand {ts} existiert nicht")
            return False
        tmp = pub / ".current.new"
        if tmp.is_symlink():
            tmp.unlink()
        tmp.symlink_to(f"snapshots/{ts}")
        os.replace(tmp, pub / "current")
        return True

    # ============================================================ Schluessel
    def export_key(self, kind=PROD):
        """Öffentlichen Schlüssel eines Repos nach <repo>/repo-key.asc schreiben (und zurückgeben)."""
        if self.dry:
            return None
        out = keys.export(self.cfg, [kind])
        if "BEGIN PGP PUBLIC KEY" not in out:
            return None
        self.pub(kind).mkdir(parents=True, exist_ok=True)
        (self.pub(kind) / "repo-key.asc").write_text(out)
        return out

    # ============================================================ Herstellersignatur (Checkmk)
    def _verifier(self):
        if self._cmk_verifier is None:
            from .cmksig import Verifier

            def fetch(u):
                with self._open(u, timeout=30) as r:
                    return r.read()
            self._cmk_verifier = Verifier(self.cfg, fetch, self.log)
        return self._cmk_verifier

    @staticmethod
    def _memo_key(path):
        st = Path(path).stat()
        return (str(Path(path).resolve()), st.st_size, st.st_mtime_ns)

    def _remember(self, path, res):
        try:
            key = self._memo_key(path)
        except OSError:
            return
        with self._sig_lock:
            self._sig_memo[key] = res

    def verify_checkmk_file(self, path):
        """Signatur eines Checkmk-Pakets prüfen. Liefert (ok, Fingerabdruck | Fehlertext).

        Pflicht und nicht abschaltbar. Ist die Prüfung gerade nicht möglich (gpg/rpmkeys fehlt, Schlüssel
        nicht ladbar), wird SigUnavailable ausgelöst: Dann wird nichts übernommen oder ausgerollt, aber auch
        nichts aussortiert. Das Ergebnis wird nur innerhalb eines Laufs gemerkt (gleiche Datei, Größe und
        Änderungszeit); jeder neue Lauf prüft wieder.
        """
        from .cmksig import KeyMismatch, SigError, SigUnavailable
        try:
            key = self._memo_key(path)
        except OSError as e:
            return False, f"Datei nicht lesbar: {e}"
        with self._sig_lock:
            if key in self._sig_memo:
                return self._sig_memo[key]
        try:
            res = (True, self._verifier().verify(path, DL_BASE))
        except KeyMismatch as e:
            with self._sig_lock:
                if not any(f.get("what") == "Checkmk-Schluessel" for f in self.sig_failures):
                    self.sig_failures.append({"time": now().isoformat(timespec="seconds"), "what": "Checkmk-Schluessel",
                                              "file": "Check_MK-pubkey.gpg", "reason": str(e)})
            raise
        except SigUnavailable:
            raise
        except SigError as e:
            res = (False, str(e))
        except Exception as e:          # beschaedigtes Archiv o. ae. – im Zweifel ungueltig
            res = (False, f"Paket nicht prüfbar ({e})")
        with self._sig_lock:
            self._sig_memo[key] = res
        return res

    def _verify_or_none(self, path, ctx):
        """Wie verify_checkmk_file, aber 'Prüfung nicht möglich' -> None (mit Fehlermeldung)."""
        from .cmksig import SigUnavailable
        try:
            return self.verify_checkmk_file(path)
        except SigUnavailable as e:
            self.log.err(f"  Signaturprüfung nicht möglich ({ctx}): {e} – nichts übernommen/ausgerollt")
            return None

    def reject(self, path, reason, what):
        """Datei ohne gültige Signatur aussortieren (nach quarantaene/abgelehnt) und für die Meldung merken."""
        path = Path(path)
        self.log.err(f"  SIGNATUR UNGUELTIG – {what}: {reason}")
        self.sig_failures.append({"time": now().isoformat(timespec="seconds"), "what": what,
                                  "file": path.name.removesuffix(".part"), "reason": reason})
        if self.dry:
            self.log.info(dim(f"[DRY-RUN] {path} nach {self.rejected_dir} verschieben"))
            return
        try:
            self.rejected_dir.mkdir(parents=True, exist_ok=True)
            target = self.rejected_dir / f"{stamp()}-{path.name.removesuffix('.part')}"
            shutil.move(str(path), str(target))
            self.log.info(f"  aussortiert: {target}")
            old = sorted(self.rejected_dir.iterdir(), key=lambda f: f.stat().st_mtime)
            for f in old[:-KEEP_REJECTED]:
                f.unlink(missing_ok=True)
        except OSError as e:
            path.unlink(missing_ok=True)
            self.log.warn(f"  konnte nicht aufbewahrt werden ({e}) – gelöscht")

    def published_checkmk_files(self, p, kind=PROD):
        """Veröffentlichte Checkmk-Pakete eines Profils in einem Repo – genau die Dateien, die die Systeme laden."""
        if p["family"] == "apt":
            pool = self.pub(kind) / "checkmk" / "pool"
            return sorted(pool.rglob(f"check-mk-*_0.{p['cmk_tag']}_amd64.deb")) if pool.exists() else []
        d = self._cmk_rpm_dir(p, kind)
        return sorted(f for f in d.glob("check-mk-*.rpm") if RPM_RE.match(f.name)) if d.exists() else []

    def withdraw_checkmk(self, p, name, kind=None):
        """Paket aus den veröffentlichten Repos eines Profils nehmen und danach neu abgleichen
        (ist die Datei in der Ablage gültig, wird sie frisch aufgenommen; die Ablage bleibt unberührt)."""
        m = (DEB_RE if p["family"] == "apt" else RPM_RE).match(name.removesuffix(".part"))
        if not m:
            return False
        kinds = [kind] if kind else [TEST, PROD]
        self.log.warn(f"  {p['id']}: {name} wird aus dem Repo genommen ({', '.join(kinds)})")
        if self.dry:
            return True
        with self._pub_lock:
            for k in kinds:
                if p["family"] == "apt":
                    repo = self._apt_cmk_repo(p, k)
                    if self.aptly("repo", "show", repo, mutating=False, quiet=True)[0] == 0:
                        self.aptly("repo", "remove", repo, f"check-mk-{m[1]}-{m[2]}", quiet=True)
                else:
                    (self._cmk_rpm_dir(p, k) / name).unlink(missing_ok=True)
        ok = all([self.ensure_checkmk_repo(p, k) for k in kinds])
        if p["family"] == "apt":
            self.aptly("db", "cleanup", quiet=True)
        return ok

    def verify_store(self):
        """Bestand prüfen: Ablage und veröffentlichte Kopien aller Checkmk-Pakete.
        Ungültige Dateien werden aussortiert und aus dem Repo genommen.
        Liefert die Anzahl aussortierter Dateien, -1 wenn die Prüfung nicht möglich war."""
        from .cmksig import SigUnavailable
        bad = 0
        if not any(self.checkmk_files(p) or self.published_checkmk_files(p, TEST) or self.published_checkmk_files(p, PROD)
                   for p in self.cfg["os_profiles"].values()):
            self.log.info("Checkmk-Pakete: keine im Repo")
            return 0
        try:
            self._verifier().ensure_key(DL_BASE)
        except SigUnavailable as e:
            self.log.err(f"Signaturprüfung der Checkmk-Pakete nicht möglich: {e}")
            return -1
        for p in self.cfg["os_profiles"].values():
            for d in self.checkmk_files(p):
                res = self._verify_or_none(d["file"], d["file"].name)
                if res is None:
                    return -1
                if not res[0]:
                    bad += 1
                    self.reject(d["file"], res[1], f"Checkmk {d['version']} ({p['id']}) in der Ablage")
                    self.withdraw_checkmk(p, d["file"].name)
            for kind in (TEST, PROD):
                for f in self.published_checkmk_files(p, kind):
                    res = self._verify_or_none(f, f.name)
                    if res is None:
                        return -1
                    ok, info = res
                    if not ok:
                        bad += 1
                        self.log.err(f"  SIGNATUR UNGUELTIG – veröffentlichte Kopie {f.name} ({p['id']}, {kind}): {info}")
                        self.sig_failures.append({"time": now().isoformat(timespec="seconds"),
                                                  "what": f"veröffentlichte Kopie ({p['id']}, {kind}-Repo)",
                                                  "file": f.name, "reason": info})
                        self.withdraw_checkmk(p, f.name, kind)
        n = sum(len(self.checkmk_files(p)) for p in self.cfg["os_profiles"].values())
        if bad:
            self.log.err(f"Checkmk-Pakete: {bad} ohne gültige Signatur – aussortiert und aus dem Repo genommen")
        else:
            self.log.ok(f"Checkmk-Pakete: alle {n} mit gültiger Signatur von Checkmk")
        return bad

    def verify_for_rollout(self, p, edition, ver, kind=PROD):
        """Unmittelbar vor dem Ausrollen: die veröffentlichte Datei erneut gegen die Signatur prüfen.
        Labor und Kanal Sofort (kind=TEST) bekommen Repo 1 und Repo 2 – die Datei kann in beiden liegen."""
        def find(k):
            return [f for f in self.published_checkmk_files(p, k)
                    if (m := (DEB_RE if p["family"] == "apt" else RPM_RE).match(f.name)) and m[1] == edition
                    and m[2] == ver]
        files = find(kind)
        if not files and kind == TEST:
            files, kind = find(PROD), PROD
        if not files and p["family"] == "apt":
            # apt: Liegt die veroeffentlichte Datei woanders als erwartet, die Ablage pruefen. Die Systeme pruefen
            # ohnehin die Pruefsumme aus der signierten Release-Datei, die beim Aufnehmen der Datei entstand.
            files = [d["file"] for d in self.checkmk_files(p) if d["edition"] == edition and d["version"] == ver]
            if files:
                self.log.warn(f"  {p['id']}: veröffentlichte Datei von {ver} nicht gefunden – prüfe die Ablage")
        if not files:
            if self.dry:
                return True, ""
            return False, (f"check-mk-{edition}-{ver} ist für {p['id']} nicht im "
                           f"{'Repo 2 (Freigabe)' if kind == PROD else 'Repo 1 oder Repo 2'}")
        for f in files:
            res = self._verify_or_none(f, f.name)
            if res is None:
                return False, f"Signaturprüfung von {f.name} nicht möglich – nicht ausgerollt"
            ok, info = res
            if not ok:
                self.log.err(f"  SIGNATUR UNGUELTIG – {f.name} vor dem Ausrollen: {info}")
                self.sig_failures.append({"time": now().isoformat(timespec="seconds"),
                                          "what": f"vor dem Ausrollen ({p['id']}, {kind}-Repo)", "file": f.name,
                                          "reason": info})
                self.withdraw_checkmk(p, f.name, kind)
                return False, f"Signaturprüfung von {f.name} fehlgeschlagen ({info}) – nicht ausgerollt"
        return True, ""

    def import_checkmk(self, path, profile_id=None, target=TEST, comment=""):
        """Ein Checkmk-Paket von Hand aufnehmen (z. B. vom Kundenportal geladen) – nur mit gültiger Signatur.
        target=TEST: in Repo 1. target=PROD: selbst getestet -> zusätzlich direkt freigeben (Freigabe-Repo)."""
        src = Path(path)
        if not src.is_file():
            self.log.err(f"Datei nicht gefunden: {src}")
            return False
        name = src.name
        md, mr = DEB_RE.match(name), RPM_RE.match(name)
        if not (md or mr):
            self.log.err("Dateiname passt nicht zu einem Checkmk-Paket "
                         "(check-mk-<edition>-<version>_0.<os>_amd64.deb bzw. ...-<os>-<n>.x86_64.rpm)")
            return False
        tag = (md or mr)[3]
        profs = [p for p in self.cfg["os_profiles"].values()
                 if (p["family"] == "apt") == bool(md) and p["cmk_tag"] == tag
                 and (not profile_id or p["id"] == profile_id)]
        if not profs:
            self.log.err(f"Kein Betriebssystem-Profil passt zu '{tag}'" + (f" ({profile_id})" if profile_id else ""))
            return False
        qdir = self.quarantine_dir / "import"
        part = qdir / (name + ".part")
        if not self.dry:
            qdir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, part)
        res = self._verify_or_none(part if not self.dry else src, name)
        if res is None:
            part.unlink(missing_ok=True)
            return False
        ok, info = res
        if not ok:
            if not self.dry:
                self.reject(part, info, f"Import {name}")
            else:
                self.log.err(f"  Signatur ungültig: {info}")
            return False
        self.log.ok(f"  Signatur von Checkmk geprüft (Schlüssel {info[-16:]})")
        if self.dry:
            self.log.info(dim(f"[DRY-RUN] {name} für {', '.join(p['id'] for p in profs)} aufnehmen"))
            return True
        good = True
        for p in profs:
            dest = self.cmk_dir / p["id"] / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(part, dest)
            if self.add_package(p, dest):
                self.log.ok(f"  {name} für {p['id']} in Repo 1 veröffentlicht")
            else:
                good = False
        part.unlink(missing_ok=True)
        if good and target == PROD:
            from .release import Releases, cmk_key
            ed, ver = (md or mr)[1], (md or mr)[2]
            rel = Releases(self)
            rel.set_test("checkmk", cmk_key(ed, ver), True, comment=comment or "manuell getestet (Import)")
            good = rel.release_checkmk(ed, ver, comment=comment or "manuell getestet und aufgenommen",
                                       mode="manuell", allow_untested=True)
        return good

    def checkmk_public_key(self):
        """Öffentlicher Signaturschlüssel von Checkmk (armored) – für die Vorbereitung der rpm-Systeme."""
        v = self._verifier()
        v.ensure_key(DL_BASE)
        return v.export_armored()

    def flush_sig_alerts(self):
        """Abgelehnte Pakete dieses Laufs im Zustand festhalten und per Teams melden (einmal je Lauf)."""
        if not self.sig_failures:
            return
        fails, self.sig_failures = self.sig_failures, []
        from .notify import signature_alarm
        signature_alarm(self.cfg, self.log, fails, self.dry)

    # ============================================================ Checkmk-Pakete
    def migrate_checkmk_layout(self):
        """Version 0.1: Pakete lagen direkt in checkmk/, Repo hiess 'checkmk' (nur Ubuntu)."""
        for f in list(self.cmk_dir.glob("check-mk-*.deb")):
            m = DEB_RE.match(f.name)
            prof = next((p for p in self.cfg["os_profiles"].values()
                         if p["family"] == "apt" and m and p["cmk_tag"] == m[3]), None)
            if prof and not self.dry:
                (self.cmk_dir / prof["id"]).mkdir(parents=True, exist_ok=True)
                f.rename(self.cmk_dir / prof["id"] / f.name)

    def _apt_cmk_repo(self, p, kind=PROD):
        return f"checkmk-{p['codename']}" if kind == PROD else f"checkmk-test-{p['codename']}"

    def _cmk_rpm_dir(self, p, kind):
        return self.pub(kind) / "rpm" / p["id"] / "checkmk"

    def _wanted_checkmk(self, p, kind):
        """Dateien der Ablage, die in ein Repo gehören.
        Repo 1 (Test): nur, was noch nicht freigegeben ist (neu, im Test, getestet). Repo 2 (Freigabe): nur
        freigegebene Versionen. Eine Version liegt also nie in beiden Repos."""
        files = self.checkmk_files(p)
        from .release import in_repo1, released_set
        if kind == TEST:
            return [d for d in files if in_repo1(d["edition"], d["version"])]
        rel = released_set(p["id"])
        return [d for d in files if (d["edition"], d["version"]) in rel]

    def _apt_repo_packages(self, name):
        rc, out = self.aptly("repo", "show", "-with-packages", name, mutating=False, quiet=True)
        pk = set()
        for line in out.splitlines() if rc == 0 else []:
            m = re.match(r"^\s+(check-mk-[a-z]+-\d+\.\d+\.\d+(?:p\d+)?)_", line)
            if m:
                pk.add(m[1])
        return pk

    def ensure_checkmk_repo(self, p, kind=None):
        """Checkmk-Repo eines Profils abgleichen und veröffentlichen (auch leer). kind=None: beide Repos.

        Test-Repo: alle Pakete der Ablage. Freigabe-Repo: nur freigegebene Versionen. Jede Datei wird vor dem
        Aufnehmen gegen die Signatur von Checkmk geprüft.
        """
        if kind is None:
            a = self.ensure_checkmk_repo(p, TEST)
            return self.ensure_checkmk_repo(p, PROD) and a
        self.migrate_checkmk_layout()
        wanted = self._wanted_checkmk(p, kind)
        if self.dry:
            self.log.info(dim(f"[DRY-RUN] Checkmk-Repo {p['id']} ({kind}) abgleichen: {len(wanted)} Paket(e)"))
            return True
        prefix = self.prefix(kind, "checkmk")
        if p["family"] == "apt":
            name, cn = self._apt_cmk_repo(p, kind), p["codename"]
            with self._pub_lock:
                if self.aptly("repo", "show", name, mutating=False, quiet=True)[0] != 0:
                    if kind == PROD and self.aptly("repo", "show", "checkmk", mutating=False, quiet=True)[0] == 0 \
                            and ("checkmk", cn) in self.published():
                        self.aptly("repo", "rename", "checkmk", name, quiet=True)     # Uebernahme aus 0.1
                    else:
                        self.aptly("repo", "create", f"-distribution={cn}", "-component=main", name, quiet=True)
                have = self._apt_repo_packages(name)
                want = {f"check-mk-{d['edition']}-{d['version']}": d for d in wanted}
                for pkg in sorted(have - set(want)):
                    self.aptly("repo", "remove", name, pkg, quiet=True)
                for pkg in sorted(set(want) - have):
                    f = want[pkg]["file"]
                    res = self._verify_or_none(f, f.name)
                    if res is None:
                        continue
                    if not res[0]:
                        self.reject(f, res[1], f"Checkmk-Paket {f.name} ({p['id']})")
                        continue
                    if self.aptly("repo", "add", name, str(f), quiet=True)[0]:
                        self.log.err(f"{f.name} konnte nicht ins {kind}-Repo aufgenommen werden")
                if (prefix, cn) not in self.published():
                    ok = self.aptly("publish", "repo", *self._gpg(kind), "-architectures=amd64",
                                    f"-distribution={cn}", name, prefix, quiet=True)[0] == 0
                else:
                    ok = self.aptly("publish", "update", *self._gpg(kind), cn, prefix, quiet=True)[0] == 0
            return ok
        # rpm: Verzeichnis + createrepo_c + signierte Metadaten
        d = self._cmk_rpm_dir(p, kind)
        if not shutil.which("createrepo_c"):
            return False
        d.mkdir(parents=True, exist_ok=True)
        want = {w["file"].name: w["file"] for w in wanted}
        with self._pub_lock:
            for f in d.glob("*.rpm"):
                if f.name not in want:
                    f.unlink()
            for n, f in want.items():
                if not (d / n).exists():
                    res = self._verify_or_none(f, f.name)
                    if res is None:         # nie ungeprueft veroeffentlichen
                        continue
                    if not res[0]:
                        self.reject(f, res[1], f"Checkmk-Paket {f.name} ({p['id']})")
                        continue
                    os.link(f, d / n)
            if run(["createrepo_c", "-q", "--update", str(d)], self.log)[0]:
                return False
            md = d / "repodata" / "repomd.xml"
            Path(f"{md}.asc").unlink(missing_ok=True)
            if keys.fpr(self.cfg, kind) and not keys.sign_file(self.cfg, kind, md, self.log):
                self.log.err(f"{md} konnte nicht signiert werden")
                return False
        return True

    def checkmk_files(self, p):
        """Checkmk-Pakete in der Ablage (geprüft) – Grundlage beider Repos."""
        res = []
        for f in (self.cmk_dir / p["id"]).glob("check-mk-*"):
            m = (DEB_RE if p["family"] == "apt" else RPM_RE).match(f.name)
            if m and m[3] == p["cmk_tag"]:
                res.append({"edition": m[1], "version": m[2], "file": f})
        return sorted(res, key=lambda d: vparse(d["version"]))

    def repo_versions(self, p, kind=PROD):
        """Versionen der eingestellten Edition in einem Repo (Repo 1 = noch nicht freigegeben, Repo 2 = freigegeben)."""
        ed = self.cfg["checkmk"]["edition"]
        return [d["version"] for d in self._wanted_checkmk(p, kind) if d["edition"] == ed]

    def available_versions(self, p, kind=PROD):
        """Was ein System bekommen kann: Kanal Freigabe nur Repo 2, Labor und Kanal Sofort Repo 2 und Repo 1."""
        vs = set(self.repo_versions(p, PROD))
        if kind == TEST:
            vs |= set(self.repo_versions(p, TEST))
        return sorted(vs, key=lambda v: vparse(v) or (0,))

    def all_versions(self, kind=PROD):
        vs = set()
        for p in self.cfg["os_profiles"].values():
            vs.update(self.repo_versions(p, kind))
        return sorted(vs, key=vparse)

    def in_repo(self, p, ver, kind=TEST, edition=None):
        ed = edition or self.cfg["checkmk"]["edition"]
        if not any(d["edition"] == ed and d["version"] == ver for d in self.checkmk_files(p)):
            return False
        if p["family"] == "apt":
            return f"check-mk-{ed}-{ver}" in self._apt_repo_packages(self._apt_cmk_repo(p, kind))
        return any(RPM_RE.match(f.name) and RPM_RE.match(f.name)[1] == ed and RPM_RE.match(f.name)[2] == ver
                   for f in self._cmk_rpm_dir(p, kind).glob("check-mk-*.rpm"))

    # ------------------------------------------------------------ Download
    # ============================================================ Checkmk-Pakete: Nutzung und Bereinigung
    def checkmk_usage(self):
        """Alle Checkmk-Pakete im Repo mit Nutzung und Lösch-Empfehlung.

        Ein Paket gilt als entbehrlich, wenn es keine Site mehr braucht:
          - andere Edition als eingestellt und von keiner Site genutzt, oder
          - alle Sites auf diesem Betriebssystem laufen bereits auf einer neueren Version und
            die Version ist älter als die des Masters (die bleibt für neue Kunden im Repo).
        Ist von einem System mit Site die Version unbekannt, wird auf dessen OS nichts als entbehrlich markiert.
        """
        inv = inventory()
        ck = self.cfg["checkmk"]
        ed = ck["edition"]
        m = self.cfg["master"]
        systems = [dict(c, role="kunde") for c in self.cfg["customers"] if c.get("enabled", True)]
        if m.get("host"):
            systems.append(dict(m, role="master"))
        master_base = vbase((inv.get(m.get("name"), {}) or {}).get("checkmk") or "")
        unknown_profile = [s["name"] for s in systems if s.get("site") and not (inv.get(s["name"]) or {}).get("profile")]
        from .release import data as _rd, in_repo1, released_set
        rel_data = _rd()["checkmk"]
        released = {pid: released_set(pid) for pid in self.cfg["os_profiles"]}
        out = []
        for p in self.cfg["os_profiles"].values():
            sites = []
            for s in systems:
                i = inv.get(s["name"]) or {}
                if s.get("site") and i.get("profile") == p["id"]:
                    sites.append((s["name"], vbase(i.get("checkmk") or ""), i.get("edition")))
                elif s.get("site") and p.get("upgrade_from") and i.get("profile") == p["upgrade_from"]:
                    # Ziel eines OS-Upgrades: dieselbe Version wird nach dem Upgrade gebraucht
                    sites.append((f"{s['name']} (nach dem OS-Upgrade)", vbase(i.get("checkmk") or ""),
                                  i.get("edition")))
            for d in self.checkmk_files(p):
                v, e = d["version"], d["edition"]
                users = [n for n, sv, se in sites if sv == v and se == e]
                removable, reason = False, ""
                if users:
                    reason = "installiert auf " + ", ".join(users)
                elif unknown_profile:
                    reason = "Betriebssystem unbekannt bei: " + ", ".join(unknown_profile)
                elif any(not sv for _, sv, _ in sites):
                    reason = "Checkmk-Version unbekannt bei: " + ", ".join(n for n, sv, _ in sites if not sv)
                elif e != ed and master_base and vparse(v) < vparse(master_base):
                    removable, reason = True, f"Edition {e}, von keiner Site genutzt und älter als der Master"
                elif e != ed:
                    reason = f"andere Edition ({e}) – bleibt für einen Editionswechsel"
                elif master_base and vparse(v) >= vparse(master_base):
                    reason = ("Version des Masters (bleibt für neue Kunden)" if v == master_base
                              else "neuer als der Master (Update steht an)")
                elif not master_base:
                    reason = "Version des Masters unbekannt"
                elif any(vparse(sv) <= vparse(v) for _, sv, _ in sites):
                    reason = "wird noch für ein Update gebraucht"
                else:
                    removable = True
                    reason = ("alle Sites auf neuerer Version" if sites else "älter als der Master, keine Site auf diesem OS")
                f = d["file"]
                rel_e = rel_data.get(f"{e}:{v}") or {}
                out.append({"profile": p["id"], "label": p.get("label", p["id"]), "edition": e, "version": v,
                            "file": f.name, "size": f.stat().st_size if f.exists() else 0,
                            "used_by": users, "removable": removable, "reason": reason,
                            "status": rel_e.get("status", "neu"),
                            "in_test": in_repo1(e, v), "in_freigabe": (e, v) in released.get(p["id"], set())})
        return sorted(out, key=lambda x: (x["profile"], vparse(x["version"]), x["edition"]))

    def delete_checkmk(self, p, edition, ver):
        """Ein Checkmk-Paket aus beiden Repos und der Ablage eines Betriebssystems entfernen."""
        files = [d["file"] for d in self.checkmk_files(p) if d["edition"] == edition and d["version"] == ver]
        if not files:
            self.log.warn(f"{p['id']}: check-mk-{edition}-{ver} nicht im Repo")
            return False
        self.log.info(f"{p['id']}: entferne check-mk-{edition}-{ver}")
        if self.dry:
            self.log.info(dim(f"[DRY-RUN] {', '.join(f.name for f in files)} löschen"))
            return True
        for f in files:
            f.unlink(missing_ok=True)
        ok = self.ensure_checkmk_repo(p)
        if p["family"] == "apt":
            self.aptly("db", "cleanup", quiet=True)
        from .release import forget_checkmk
        forget_checkmk(self, edition, ver, p["id"])
        return ok

    def cleanup_checkmk(self):
        """Checkmk-Pakete nach den Aufbewahrungsregeln beider Repos entfernen. Liefert die Anzahl."""
        from .release import Releases
        return Releases(self).cleanup_checkmk()

    def _credentials(self):
        if self.cfg["checkmk"]["edition"] in ("community", "raw"):
            return None
        try:
            return open(expand(self.cfg["checkmk"]["credentials_file"])).read().strip() or None
        except OSError:
            return None

    def _open(self, url, method="GET", timeout=30):
        req = urllib.request.Request(url, method=method)
        cred = self._credentials()
        if cred:
            req.add_header("Authorization", "Basic " + base64.b64encode(cred.encode()).decode())
        return urllib.request.urlopen(req, timeout=timeout)

    def _index(self, ver):
        """Verzeichnisliste einer Version auf dem Download-Server (None = gibt es nicht)."""
        if ver in self._index_cache:
            return self._index_cache[ver]
        try:
            with self._open(f"{DL_BASE}/{ver}/", timeout=20) as r:
                text = r.read().decode(errors="replace")
        except urllib.error.HTTPError:
            text = None
        except (urllib.error.URLError, OSError) as e:
            raise ConnectionError(str(getattr(e, "reason", e)))
        self._index_cache[ver] = text
        return text

    def _head(self, url):
        try:
            with self._open(url, "HEAD", 20) as r:
                return r.status == 200
        except urllib.error.HTTPError:
            return False
        except (urllib.error.URLError, OSError) as e:
            raise ConnectionError(str(getattr(e, "reason", e)))

    def remote_exists(self, ver):
        if self._index(ver) is not None:
            return True
        return any(self._head(f"{DL_BASE}/{ver}/{checkmk_file_fallback(self.cfg['checkmk']['edition'], ver, p)}")
                   for p in self.profiles())

    def find_file(self, ver, p):
        """Dateiname des Pakets für dieses OS – oder None, wenn Checkmk es für das OS nicht gibt."""
        ed = self.cfg["checkmk"]["edition"]
        idx = self._index(ver)
        if idx:
            m = checkmk_file_regex(ed, ver, p).search(idx)
            return m.group(0) if m else None
        fb = checkmk_file_fallback(ed, ver, p)
        return fb if self._head(f"{DL_BASE}/{ver}/{fb}") else None

    def newest_patch(self, current):
        t = vparse(current)
        if not t:
            return None
        best, misses, pnum = None, 0, t[3]
        while misses < 3 and pnum < t[3] + 60:
            pnum += 1
            cand = vfmt((t[0], t[1], t[2], pnum))
            if self.remote_exists(cand):
                best, misses = cand, 0
            else:
                misses += 1
        return best

    def newer_branches(self, current, limit=5):
        """Neueste Version jedes neueren Major-Zweigs, in Reihenfolge (z. B. ['2.6.0p4', '2.7.0p1'])."""
        t = vparse(current)
        res = []
        while t and len(res) < limit:
            found = None
            for maj, mi in ((t[0], t[1] + 1), (t[0] + 1, 0)):
                ga = f"{maj}.{mi}.0"
                if self.remote_exists(ga) or self.remote_exists(ga + "p1"):
                    found = self.newest_patch(ga) or ga
                    break
            if not found:
                break
            res.append(found)
            t = vparse(found)
        return res

    def download(self, ver, name, p):
        """Paket in die Quarantäne laden, Signatur prüfen, erst dann in die Ablage übernehmen."""
        dest = self.cmk_dir / p["id"] / name
        if dest.exists():
            res = self._verify_or_none(dest, name)
            if res is None:
                return None
            if res[0]:
                return dest
            # Datei in der Ablage ist nicht (mehr) gueltig: aussortieren und frisch beim Hersteller laden
            self.reject(dest, res[1], f"Checkmk {ver} ({p['id']}) in der Ablage")
            self.withdraw_checkmk(p, name)
        url = f"{DL_BASE}/{ver}/{name}"
        if self.dry:
            self.log.info(dim(f"[DRY-RUN] Download {url}"))
            return None
        dest.parent.mkdir(parents=True, exist_ok=True)
        qdir = self.quarantine_dir / p["id"]
        qdir.mkdir(parents=True, exist_ok=True)
        part = qdir / (name + ".part")
        self.log.info(f"Lade {url}")
        try:
            with self._open(url, timeout=60) as r, open(part, "wb") as f:
                total = int(r.headers.get("Content-Length") or 0)
                done, nextp = 0, 25
                while chunk := r.read(1 << 20):
                    f.write(chunk)
                    done += len(chunk)
                    if total and done * 100 // total >= nextp:
                        self.log.info(f"  {nextp} %")
                        nextp += 25
        except (urllib.error.URLError, OSError) as e:
            part.unlink(missing_ok=True)
            self.log.err(f"Download fehlgeschlagen: {e}")
            return None
        res = self._verify_or_none(part, name)
        if res is None:
            part.unlink(missing_ok=True)
            return None
        ok, info = res
        if not ok:
            self.reject(part, info, f"Download Checkmk {ver} ({p['id']})")
            return None
        shutil.move(str(part), str(dest))
        self._remember(dest, (True, info))
        self.log.ok(f"  fertig, Signatur von Checkmk geprüft (Schlüssel {info[-16:]})")
        return dest

    def add_package(self, p, path):
        res = self._verify_or_none(path, Path(path).name)
        if res is None:
            return False
        if not res[0]:
            self.reject(path, res[1], f"Checkmk-Paket {Path(path).name} ({p['id']})")
            return False
        m = (DEB_RE if p["family"] == "apt" else RPM_RE).match(Path(path).name)
        if m and not self.dry:
            from .release import register_checkmk
            register_checkmk(self, m[1], m[2], p, Path(path))
        return self.ensure_checkmk_repo(p)          # Test-Repo; Freigabe-Repo nur, wenn schon freigegeben

    def fetch_version(self, ver, profiles=None):
        """Version für alle (bzw. die angegebenen) Betriebssysteme laden und veröffentlichen.
        Liefert {profil: 'ok' | 'fehlt' | 'fehler'}."""
        res = {}
        for p in profiles or self.profiles():
            self.ensure_checkmk_repo(p)              # legt Repos an bzw. uebernimmt alte Struktur
            ed = self.cfg["checkmk"]["edition"]
            if any(d["edition"] == ed and d["version"] == ver for d in self.checkmk_files(p)):
                self.log.info(f"  {ver} für {p['id']}: bereits vorhanden")
                res[p["id"]] = "ok"
                continue
            try:
                name = self.find_file(ver, p)
            except ConnectionError as e:
                self.log.err(f"download.checkmk.com nicht erreichbar: {e}")
                res[p["id"]] = "fehler"
                continue
            if not name:
                self.log.warn(f"  Checkmk {ver} gibt es nicht für {p['label']} ({p['cmk_tag']})")
                res[p["id"]] = "fehlt"
                continue
            path = self.download(ver, name, p)
            if self.dry:
                res[p["id"]] = "ok"
            elif path and self.add_package(p, path):
                self.log.ok(f"  {ver} für {p['id']} in Repo 1 veröffentlicht")
                res[p["id"]] = "ok"
            else:
                res[p["id"]] = "fehler"
        return res

    def check_checkmk(self, master_version, download=True):
        """Neue Patch- und Major-Versionen suchen und (je nach Einstellung) ins Repo laden."""
        ck = self.cfg["checkmk"]
        res = {"current": master_version, "patch": None, "majors": [], "unsupported": {}}
        base = vbase(master_version or "")
        if not base:
            self.log.warn("Checkmk-Version des Masters unbekannt – Prüfung übersprungen")
            return res
        self.log.info(f"Suche neue Checkmk-Versionen (Master: {base}, Edition {ck['edition']})")
        try:
            res["patch"] = self.newest_patch(base)
            res["majors"] = self.newer_branches(res["patch"] or base)
        except ConnectionError as e:
            self.log.err(f"download.checkmk.com nicht erreichbar: {e}")
            return res
        todo = []
        if res["patch"]:
            self.log.info(f"Neuer Patch: {res['patch']}")
            if ck.get("auto_patch", True):
                todo.append(res["patch"])
        else:
            self.log.info(f"{base} ist der neueste Patch seines Zweigs")
            todo.append(base)        # Master-Version fuer jedes OS bereithalten (neue Kunden, Nachholen)
        for mv in res["majors"]:
            self.log.info(f"Neue Major-Version: {mv}")
            if ck.get("major_download", True):
                todo.append(mv)
        if download:
            for v in todo:
                out = self.fetch_version(v)
                missing = [pid for pid, s in out.items() if s == "fehlt"]
                if missing:
                    res["unsupported"][v] = missing
        if not self.dry:
            update_state(lambda s: s.update({"checkmk_check": {
                "time": now().isoformat(timespec="seconds"), **res}}))
        return res
