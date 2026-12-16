"""Repo 1 (Test) und Repo 2 (Freigabe): Stände, Freigaben, automatische Freigabe, Aufbewahrung.

Ablauf
  1. Der tägliche Sync lädt neue Checkmk-Versionen und OS-Stände in Repo 1 (Herstellersignatur geprüft)
     und legt dafür einen Eintrag an (Status 'neu').
  2. Labortest (manuell oder automatisch) setzt 'test_ok' bzw. 'test_fehler'.
  3. Freigabe – manuell oder automatisch nach den Regeln in config 'release' – prüft die Datei erneut
     (Signatur des Herstellers, SHA256 = getestete Datei), nimmt sie in Repo 2 auf, signiert mit dem
     Freigabe-Schlüssel und schreibt ein signiertes Freigabe-Protokoll nach <repo>/freigaben/.
  4. Kunden im Kanal 'freigabe' bekommen im Wartungsfenster nur, was in Repo 2 liegt.

Zustand: state.json -> "freigaben"
  checkmk: {"<edition>:<version>": {edition, version, found, status, major, files: {profil: {name, sha256}},
                                     in_test, test, release, history}}
  os:      {"<profil>": {"<stand>": {profile, snapshot, found, status, summary, in_test, test, release, history}}}
"""
import datetime as _dt
import getpass
import hashlib
import json
import os
import re

from . import keys
from .common import dim, load_state, now, update_state, vbase, vparse
from .config import release_policy
from .keys import PROD, TEST

STATUS = {
    "neu": "neu in Repo 1", "im_test": "im Labortest", "test_ok": "Test bestanden",
    "test_fehler": "Test fehlgeschlagen", "freigegeben": "freigegeben", "zurueckgezogen": "zurückgezogen",
    "ersetzt": "durch neueren Stand ersetzt", "archiviert": "aus Repo 2 entfernt (Aufbewahrung)",
    "geloescht": "gelöscht", "bereitgestellt": "für einen Rollback im Labor bereitgestellt",
}
PROVIDE_DAYS = 7          # so lange bleibt eine bereitgestellte Version mindestens in Repo 1
OPEN = ("neu", "im_test", "test_ok", "test_fehler")
MODES = {"manuell": "nur manuell", "nach_test": "automatisch nach bestandenem Labortest",
         "ungetestet": "automatisch ohne Test"}
# Anzeige der Art einer Freigabe (zusaetzlich zu den Regeln)
MODE_TEXT = dict(MODES, manuell="manuell", nach_test="automatisch nach Labortest", ungetestet="automatisch ohne Test",
                 uebernommen="übernommen bei der Umstellung", im_einsatz="läuft bereits auf dem Master",
                 erststand="erster Stand (automatisch)", editionswechsel="Editionswechsel",
                 os_upgrade="mit dem OS-Upgrade freigegeben")


def who():
    return os.environ.get("UMC_USER") or getpass.getuser()


def _iso(t=None):
    return (t or now()).isoformat(timespec="seconds")


def age_days(iso):
    try:
        return (now() - _dt.datetime.fromisoformat(iso)).total_seconds() / 86400
    except (TypeError, ValueError):
        return 0.0


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def data():
    d = load_state().get("freigaben") or {}
    d.setdefault("checkmk", {})
    d.setdefault("os", {})
    d.setdefault("upgrade", {})
    return d


def _update(fn):
    def wrap(s):
        d = s.setdefault("freigaben", {})
        d.setdefault("checkmk", {})
        d.setdefault("os", {})
        d.setdefault("upgrade", {})
        fn(d)
    update_state(wrap)


def _hist(entry, event, text="", by=None):
    entry.setdefault("history", []).append({"time": _iso(), "event": event, "by": by or who(), "text": text})
    del entry["history"][:-30]


def cmk_key(edition, ver):
    return f"{edition}:{ver}"


def released_set(pid):
    """{(edition, version)} in Repo 2 für ein Betriebssystem."""
    res = set()
    for e in data()["checkmk"].values():
        if e.get("status") == "freigegeben" and (not e.get("files") or pid in e["files"]):
            res.add((e["edition"], e["version"]))
    return res


def in_repo1(edition, ver):
    """Gehört diese Version in Repo 1 (Test)? Nur solange sie noch nicht freigegeben ist."""
    e = data()["checkmk"].get(cmk_key(edition, ver))
    if e is None:                       # Datei ohne Eintrag (sollte es nicht geben): sichtbar lassen
        return True
    return e.get("status") in OPEN + ("bereitgestellt",) and e.get("in_test", True) is not False


def test_removed(pid):
    """{(edition, version)}, die nach der Aufbewahrung nicht mehr in Repo 1 gehören."""
    return {(e["edition"], e["version"]) for e in data()["checkmk"].values() if e.get("in_test") is False}


def production_versions(cfg, edition):
    """Produktivstand: je Zweig die neueste freigegebene Version (und die Version des Masters).
    Bleibt auch in Repo 1, damit das Labor vor einem Test darauf zurückgesetzt werden kann."""
    best = {}
    for e in data()["checkmk"].values():
        if e["edition"] == edition and e.get("status") == "freigegeben":
            b = _branch(e["version"])
            if b and (b not in best or vparse(e["version"]) > vparse(best[b])):
                best[b] = e["version"]
    res = set(best.values())
    mv = _master_version(cfg)
    if mv:
        res.add(mv)
    return res


def baseline(cfg, edition, ver):
    """Ausgangsstand für den Labortest von 'ver': der Produktivstand desselben Zweigs (sonst des
    vorherigen Zweigs bei einer Major-Version), der älter als 'ver' ist – oder None."""
    pool = [v for v in production_versions(cfg, edition) if vparse(v) and vparse(v) < vparse(ver)]
    same = [v for v in pool if _branch(v) == _branch(ver)]
    pool = same or pool
    return max(pool, key=vparse) if pool else None


def _master_version(cfg):
    inv = load_state().get("inventory", {})
    return vbase((inv.get(cfg["master"].get("name")) or {}).get("checkmk") or "")


def _branch(v):
    t = vparse(v or "")
    return t[:3] if t else None


# ================================================================ neue Staende registrieren (Sync)
def register_checkmk(repo, edition, ver, p, path):
    """Neue Checkmk-Datei in Repo 1 festhalten (je Version ein Eintrag, Dateien je Betriebssystem)."""
    if repo.dry:
        return
    digest = sha256(path)
    mver = _master_version(repo.cfg)
    fresh = []

    def fn(d):
        k = cmk_key(edition, ver)
        e = d["checkmk"].get(k)
        if not e:
            e = {"edition": edition, "version": ver, "found": _iso(), "status": "neu", "files": {},
                 "in_test": True, "test": None, "release": None}
            if mver and _branch(ver) and _branch(mver) and _branch(ver) > _branch(mver):
                e["major"] = True
            if mver and ver == mver:
                # laeuft schon auf dem Master – ist damit im Einsatz und gilt als freigegeben
                e["status"] = "freigegeben"
                e["release"] = {"time": _iso(), "by": "automatisch", "mode": "im_einsatz",
                                "comment": "Version des Masters"}
                _hist(e, "freigegeben", "läuft bereits auf dem Master", "automatisch")
            else:
                _hist(e, "neu", f"in Repo 1 ({p['id']})", "sync")
                fresh.append(k)
            d["checkmk"][k] = e
        old = (e["files"].get(p["id"]) or {}).get("sha256")
        if old and old != digest and e["status"] in ("freigegeben",):
            _hist(e, "datei_geaendert", f"{p['id']}: andere Datei als bei der Freigabe", "sync")
        e["files"][p["id"]] = {"name": path.name, "sha256": digest}
        if e["status"] == "geloescht":          # frueher aufgeraeumt, jetzt erneut geladen
            e["status"], e["in_test"] = "neu", True
            _hist(e, "neu", f"erneut in Repo 1 ({p['id']})", "sync")
        if e.get("in_test") is False:          # bewusst erneut geladen (z. B. fuer das Labor)
            e["in_test"] = True
    _update(fn)
    if fresh:
        repo.new_checkmk.append((edition, ver))


def register_os(repo, pid, snap):
    """Neuen OS-Stand in Repo 1 festhalten (mit Zusammenfassung der Änderungen zum Freigabe-Repo)."""
    if repo.dry:
        return
    p = repo.profile(pid)
    base = repo.current_snapshot(p, PROD) if p else None
    summary = os_diff(repo, p, base, snap) if p else {}

    def fn(d):
        lst = d["os"].setdefault(pid, {})
        if snap not in lst:
            e = {"profile": pid, "snapshot": snap, "found": _iso(), "status": "neu", "summary": summary,
                 "in_test": True, "test": None, "release": None}
            _hist(e, "neu", "in Repo 1", "sync")
            for s2, y in lst.items():      # aeltere, nie getestete Staende sind damit ueberholt
                if y.get("status") == "neu":
                    y["status"] = "ersetzt"
                    _hist(y, "ersetzt", f"neuerer Stand {snap} in Repo 1", "sync")
            lst[snap] = e
    _update(fn)


def os_diff(repo, p, old, new):
    """Kurze Zusammenfassung, was sich zwischen zwei Ständen ändert."""
    res = {"base": old, "changed": 0, "added": 0, "removed": 0, "kernel": False, "packages": []}
    if not old or old == new:
        return res
    try:
        if p["family"] == "apt":
            rc, out = repo.aptly("snapshot", "diff", old, new, mutating=False, quiet=True, timeout=600)
            for line in out.splitlines() if rc == 0 else []:
                if line[:1] not in "!+-" or "|" not in line:
                    continue
                parts = [x.strip() for x in line[1:].split("|")]
                if len(parts) < 4:
                    continue
                name, a, b = parts[1], parts[2], parts[3]
                kind = {"!": "changed", "+": "added", "-": "removed"}[line[0]]
                res[kind] += 1
                if name.startswith(("linux-image", "linux-modules", "kernel")):
                    res["kernel"] = True
                if len(res["packages"]) < 40:
                    res["packages"].append(f"{name} {a or '–'} -> {b or '–'}")
        else:
            def names(snap):
                d = repo.pub(TEST) / "rpm" / p["id"] / "snapshots" / snap
                if not d.exists():
                    d = repo.pub(PROD) / "rpm" / p["id"] / "snapshots" / snap
                return {f.name for f in d.rglob("*.rpm")} if d.exists() else set()
            a, b = names(old), names(new)
            res["added"], res["removed"] = len(b - a), len(a - b)
            res["changed"] = min(res["added"], res["removed"])
            res["kernel"] = any(n.startswith(("kernel-", "kernel-core")) for n in b - a)
            res["packages"] = sorted(b - a)[:40]
    except Exception as e:      # Zusammenfassung ist nur Information
        res["error"] = str(e)
    return res


def lab_for(cfg, pid):
    """Gibt es ein aktives Labor-System mit diesem Betriebssystem?"""
    inv = load_state().get("inventory", {})
    return any((inv.get(t["name"]) or {}).get("profile") == pid
               for t in cfg.get("lab_systems", []) if t.get("enabled", True))


def lab_checkmk(cfg):
    """Gibt es ein aktives Labor-System mit Checkmk-Site?"""
    return any(t.get("site") and t.get("enabled", True) for t in cfg.get("lab_systems", []))


# Voreinstellungen fuer die Freigabe-Regeln (Menue und Weboberflaeche)
PRESETS = {
    "sicher": ("Sicher (empfohlen)",
               "Checkmk nur von Hand, Betriebssysteme nach bestandenem Labortest + 1 Tag Wartezeit",
               {"checkmk": {"mode": "manuell", "wait_days": 0},
                "os": {"mode": "nach_test", "wait_days": 1, "ohne_labor": "manuell"}}),
    "labor": ("Automatisch nach Labortest",
              "Checkmk und Betriebssysteme nach bestandenem Labortest + 1 Tag Wartezeit",
              {"checkmk": {"mode": "nach_test", "wait_days": 1, "ohne_labor": "manuell"},
               "os": {"mode": "nach_test", "wait_days": 1, "ohne_labor": "manuell"}}),
    "manuell": ("Alles von Hand", "nichts wird automatisch freigegeben",
                {"checkmk": {"mode": "manuell", "wait_days": 0},
                 "os": {"mode": "manuell", "wait_days": 0, "ohne_labor": "manuell"}}),
    "ungetestet": ("Ohne Test (wie vor 0.4.7)", "alles automatisch nach 1 Tag Wartezeit, ohne Labortest",
                   {"checkmk": {"mode": "ungetestet", "wait_days": 1},
                    "os": {"mode": "ungetestet", "wait_days": 1, "ohne_labor": "ungetestet"}}),
}


def apply_preset(cfg, name):
    """Voreinstellung übernehmen (Major-Versionen bleiben nur manuell, Regeln je OS werden entfernt)."""
    import copy
    rules = PRESETS[name][2]
    cfg["release"]["checkmk"] = copy.deepcopy(rules["checkmk"])
    cfg["release"]["os"] = copy.deepcopy(rules["os"])
    cfg["release"]["os_profile"] = {}
    cfg["release"]["major_manual"] = True


def current_preset(cfg):
    """Name der passenden Voreinstellung oder None (= eigene Einstellung)."""
    r = cfg["release"]
    for name, (_, _, rules) in PRESETS.items():
        c, o = rules["checkmk"], rules["os"]
        if r.get("os_profile") or not r.get("major_manual", True):
            return None
        if r["checkmk"].get("mode") == c["mode"] and int(r["checkmk"].get("wait_days", 0)) == c["wait_days"] and \
                r["os"].get("mode") == o["mode"] and int(r["os"].get("wait_days", 0)) == o["wait_days"] and \
                r["os"].get("ohne_labor", "manuell") == o["ohne_labor"]:
            return name
    return None


def rules_text(cfg):
    """Regeln in einem Satz, z. B. für Kopfzeilen."""
    r = cfg["release"]
    word = {"manuell": "von Hand", "nach_test": "nach Labortest", "ungetestet": "automatisch ohne Test"}

    def one(x):
        t = word.get(x["mode"], x["mode"])
        if x["mode"] != "manuell" and int(x.get("wait_days", 0)):
            t += f" + {x['wait_days']} Tag(e)"
        return t
    txt = f"Checkmk {one(r['checkmk'])}, Betriebssysteme {one(r['os'])}"
    if r["os"]["mode"] == "nach_test":
        txt += f" (ohne Labor-System: {word.get(r['os'].get('ohne_labor', 'manuell'))})"
    if r.get("os_profile"):
        txt += f", eigene Regeln für {', '.join(sorted(r['os_profile']))}"
    pre = current_preset(cfg)
    return (f"{PRESETS[pre][0]}: " if pre else "Eigene Einstellung: ") + txt


# ================================================================ Freigaben
class Releases:
    def __init__(self, repo):
        self.repo, self.cfg, self.log, self.dry = repo, repo.cfg, repo.log, repo.dry

    # ------------------------------------------------------------ Hilfen
    def _protocol(self, name, entry):
        """Signiertes Freigabe-Protokoll in Repo 2 schreiben (freigaben/<name>.json + .asc)."""
        if self.dry:
            return None
        d = self.repo.pub(PROD) / "freigaben"
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"{name}.json"
        f.write_text(json.dumps(entry, indent=2, ensure_ascii=False) + "\n")
        if not keys.sign_file(self.cfg, PROD, f, self.log):
            self.log.warn(f"Freigabe-Protokoll {f.name} konnte nicht signiert werden")
        return f

    def _notify(self, title, lines, level="ok"):
        try:
            from .notify import Notifier
            nt = Notifier(self.cfg, self.log, self.dry)
            if nt.enabled:
                nt.send(title, level, lines)
        except Exception as e:
            self.log.warn(f"Teams-Benachrichtigung fehlgeschlagen: {e}")

    def has_lab(self, pid):
        return lab_for(self.cfg, pid)

    def lab_checkmk_possible(self):
        return lab_checkmk(self.cfg)

    # ------------------------------------------------------------ Checkmk
    def release_checkmk(self, edition, ver, *, by=None, comment="", mode="manuell", allow_untested=False):
        k = cmk_key(edition, ver)
        e = data()["checkmk"].get(k)
        if not e:
            self.log.err(f"Checkmk {ver} ({edition}) ist nicht in Repo 1")
            return False
        if e["status"] == "freigegeben":
            self.log.info(f"Checkmk {ver} ({edition}) ist bereits freigegeben")
            return True
        if e["status"] in ("geloescht",):
            self.log.err(f"Checkmk {ver} ({edition}) wurde bereits gelöscht")
            return False
        tested = e["status"] == "test_ok"
        if mode == "manuell" and not tested and not allow_untested:
            self.log.err(f"Checkmk {ver}: kein bestandener Test ({STATUS.get(e['status'], e['status'])}). "
                         "Ohne Test nur bewusst freigeben (Option --ohne-test bzw. Rückfrage).")
            return False
        self.log.step(f"Freigabe Checkmk {ver} ({edition})")
        profs = [self.repo.profile(pid) for pid in e["files"] if self.repo.profile(pid)]
        if not profs:
            self.log.err("Keine Paketdateien zu dieser Version in der Ablage")
            return False
        for p in profs:
            f = next((d["file"] for d in self.repo.checkmk_files(p)
                      if d["edition"] == edition and d["version"] == ver), None)
            if not f:
                self.log.err(f"{p['id']}: Datei fehlt in der Ablage")
                return False
            res = self.repo._verify_or_none(f, f.name)
            if res is None:
                return False
            if not res[0]:
                self.repo.reject(f, res[1], f"Freigabe Checkmk {ver} ({p['id']})")
                self.repo.withdraw_checkmk(p, f.name)
                return False
            want = e["files"][p["id"]].get("sha256")
            if want and sha256(f) != want:
                self.log.err(f"{p['id']}: Datei weicht von der getesteten ab (SHA256) – Freigabe abgebrochen")
                self.repo.sig_failures.append({"time": _iso(), "what": f"Freigabe Checkmk {ver} ({p['id']})",
                                               "file": f.name, "reason": "SHA256 weicht von der getesteten Datei ab"})
                return False
            self.log.ok(f"  {p['id']}: {f.name} – Signatur von Checkmk gültig, Datei = getestete Datei")
        if self.dry:
            self.log.info(dim(f"[DRY-RUN] Checkmk {ver} in Repo 2 aufnehmen"))
            return True
        rel = {"time": _iso(), "by": by or who(), "mode": mode, "comment": comment,
               "test": e.get("test"), "tested": tested}

        def fn(d):
            x = d["checkmk"][k]
            x["status"], x["release"] = "freigegeben", rel
            x["in_test"] = False                      # liegt ab jetzt nur noch in Repo 2
            _hist(x, "freigegeben", f"{MODES.get(mode, mode)}" + (f" – {comment}" if comment else ""), rel["by"])
        _update(fn)
        # Repo 2 aufnehmen, Repo 1 entfernen (eine Version liegt nie in beiden Repos)
        ok = all([self.repo.ensure_checkmk_repo(p) for p in profs])
        entry = dict(data()["checkmk"][k], repo="freigabe")
        self._protocol(f"checkmk-{edition}-{ver}", entry)
        self.log.ok(f"Checkmk {ver} ({edition}) freigegeben: jetzt in Repo 2, aus Repo 1 entfernt – kommt im nächsten "
                    "Wartungsfenster zu den Kunden")
        self._notify(f"Freigegeben: Checkmk {ver}", [
            f"**Checkmk {ver}** ({edition}) liegt jetzt in Repo 2.",
            f"Freigabe: {MODES.get(mode, mode)} durch {rel['by']}" + (f" – {comment}" if comment else ""),
            "Test: " + ("bestanden" if tested else "ohne Labortest"),
            "Wird im nächsten Wartungsfenster bei den Kunden eingespielt."])
        return ok

    def revoke_checkmk(self, edition, ver, *, by=None, comment=""):
        k = cmk_key(edition, ver)
        e = data()["checkmk"].get(k)
        if not e or e["status"] != "freigegeben":
            self.log.err(f"Checkmk {ver} ({edition}) ist nicht freigegeben")
            return False
        inv = load_state().get("inventory", {})
        users = sorted(n for n, i in inv.items() if vbase(i.get("checkmk") or "") == ver)
        if users:
            self.log.warn(f"Bereits installiert auf: {', '.join(users)} – dort bleibt die Version (kein Downgrade)")
        if self.dry:
            return True

        def fn(d):
            x = d["checkmk"][k]
            x["status"] = "zurueckgezogen"
            _hist(x, "zurueckgezogen", comment, by)
        _update(fn)
        ok = all([self.repo.ensure_checkmk_repo(p, PROD) for pid in e["files"] if (p := self.repo.profile(pid))])
        self._protocol(f"checkmk-{edition}-{ver}", dict(data()["checkmk"][k], repo="freigabe"))
        self.log.ok(f"Freigabe von Checkmk {ver} zurückgezogen")
        self._notify(f"Freigabe zurückgezogen: Checkmk {ver}", [f"durch {by or who()}" + (f" – {comment}" if comment else "")]
                     + ([f"Bereits installiert auf: {', '.join(users)}"] if users else []), "warn")
        return ok

    # ------------------------------------------------------------ OS
    def release_os(self, pid, snap=None, *, by=None, comment="", mode="manuell", allow_untested=False):
        p = self.repo.profile(pid)
        if not p:
            self.log.err(f"Unbekanntes Betriebssystem-Profil: {pid}")
            return False
        snap = snap or self.repo.current_snapshot(p, TEST)
        if not snap:
            self.log.err(f"{pid}: kein Stand in Repo 1")
            return False
        e = data()["os"].get(pid, {}).get(snap)
        if not e:      # z. B. Stand aus der Zeit vor 0.4.7
            register_os(self.repo, pid, snap)
            e = data()["os"].get(pid, {}).get(snap) or {"status": "neu"}
        if e.get("status") == "freigegeben" and self.repo.current_snapshot(p, PROD) == snap:
            self.log.info(f"{pid}: Stand {snap} ist bereits freigegeben")
            return True
        tested = e.get("status") == "test_ok"
        if mode == "manuell" and not tested and not allow_untested:
            self.log.err(f"{pid}: Stand {snap} hat keinen bestandenen Test ({STATUS.get(e.get('status'), '?')}). "
                         "Ohne Test nur bewusst freigeben (Option --ohne-test bzw. Rückfrage).")
            return False
        self.log.step(f"Freigabe {pid}: Stand {snap}")
        if not self.repo.publish_os(p, snap, PROD):
            return False
        if self.dry:
            return True
        rel = {"time": _iso(), "by": by or who(), "mode": mode, "comment": comment,
               "test": e.get("test"), "tested": tested}
        ts_new = self.repo.snapshot_time(p, snap) or ""

        def fn(d):
            lst = d["os"].setdefault(pid, {})
            x = lst.setdefault(snap, {"profile": pid, "snapshot": snap, "found": _iso(), "in_test": True,
                                      "summary": {}, "test": None})
            x["status"], x["release"] = "freigegeben", rel
            _hist(x, "freigegeben", f"{MODES.get(mode, mode)}" + (f" – {comment}" if comment else ""), rel["by"])
            for s2, y in lst.items():    # aeltere, nie freigegebene Staende sind damit ueberholt
                if s2 != snap and y.get("status") in OPEN and (self.repo.snapshot_time(p, s2) or "") < ts_new:
                    y["status"] = "ersetzt"
                    _hist(y, "ersetzt", f"durch {snap}", "automatisch")
        _update(fn)
        cur_t = self.repo.published_snapshot(p, TEST)
        if cur_t is None:                           # aptly gerade nicht lesbar: Repo 1 lieber nicht anfassen
            self.log.warn(f"{pid}: Repo 1 nicht lesbar – wird beim nächsten Lauf bereinigt")
        elif not cur_t or (self.repo.snapshot_time(p, cur_t) or "") <= ts_new:
            self.repo.publish_empty(p, TEST)        # Repo 1: nichts Neues mehr fuer dieses Betriebssystem
            self.log.info(f"{pid}: Repo 1 ist jetzt leer (der Stand liegt in Repo 2)")

            def gone(d):
                x = d["os"].get(pid, {}).get(snap)
                if x:
                    x["in_test"] = False
            _update(gone)
        self.repo.remember_snapshots()
        self._protocol(f"os-{pid}-{snap}", dict(data()["os"][pid][snap], repo="freigabe"))
        s = e.get("summary") or {}
        self.log.ok(f"{pid}: Stand {snap} freigegeben")
        self._notify(f"Freigegeben: {p.get('label', pid)} – Stand {snap}", [
            f"{s.get('changed', 0)} geänderte, {s.get('added', 0)} neue Pakete"
            + (", **neuer Kernel**" if s.get("kernel") else ""),
            f"Freigabe: {MODES.get(mode, mode)} durch {rel['by']}" + (f" – {comment}" if comment else ""),
            "Test: " + ("bestanden" if tested else "ohne Labortest")])
        return True

    def revoke_os(self, pid, *, by=None, comment=""):
        """Freigabe-Repo auf den vorherigen freigegebenen Stand zurücksetzen."""
        p = self.repo.profile(pid)
        if not p:
            self.log.err(f"Unbekanntes Betriebssystem-Profil: {pid}")
            return False
        cur = self.repo.current_snapshot(p, PROD)
        entries = data()["os"].get(pid, {})
        prev = [s for s, e in entries.items() if s != cur and e.get("status") == "freigegeben"
                and s in self.repo.snapshots(p, PROD if p["family"] != "apt" else TEST)]
        prev.sort(key=lambda s: self.repo.snapshot_time(p, s) or "")
        if not prev:
            self.log.err(f"{pid}: kein früherer freigegebener Stand vorhanden")
            return False
        back = prev[-1]
        if not self.repo.publish_os(p, back, PROD):
            return False
        if self.dry:
            return True

        def fn(d):
            lst = d["os"].setdefault(pid, {})
            if cur in lst:
                lst[cur]["status"] = "zurueckgezogen"
                _hist(lst[cur], "zurueckgezogen", f"zurück auf {back}" + (f" – {comment}" if comment else ""), by)
        _update(fn)
        self.repo.remember_snapshots()
        self.log.ok(f"{pid}: Repo 2 wieder auf {back}")
        self._notify(f"Freigabe zurückgezogen: {p.get('label', pid)}", [f"Stand {cur} zurückgezogen, wieder {back}",
                                                                         f"durch {by or who()}"], "warn")
        return True

    # ------------------------------------------------------------ für einen Rollback bereitstellen
    def provide_checkmk(self, ver, profiles=None, by=None, comment=""):
        """Checkmk-Version für einen Rollback im Labor nach Repo 1 bringen – beim Hersteller laden (Signatur geprüft),
        falls sie nicht mehr in der Ablage liegt. Sie ist kein Release-Kandidat: kein automatischer Labortest, keine
        Freigabe-Erinnerung; nach PROVIDE_DAYS Tagen räumt die Aufbewahrung sie weg, wenn sie nicht installiert ist.
        Liegt sie schon in Repo 1 oder Repo 2, ändert sich nichts. True/False."""
        ed = self.cfg["checkmk"]["edition"]
        k = cmk_key(ed, ver)
        profs = profiles or self.repo.profiles()
        before = dict(data()["checkmk"].get(k) or {})
        res = self.repo.fetch_version(ver, profs)
        bad = [pid for pid, st in res.items() if st != "ok"]
        if bad:
            why = {"fehlt": "gibt es beim Hersteller nicht für", "fehler": "nicht ladbar für"}
            self.log.err("; ".join(f"Checkmk {ver} {why.get(res[p], res[p])} {p}" for p in bad))
            if len(bad) == len(res):
                return False
        if self.dry:
            return True
        st = before.get("status")
        was_out = not before or st in ("geloescht", "archiviert", "zurueckgezogen", "ersetzt") or \
            (before.get("in_test") is False and st != "freigegeben")
        if was_out and st != "freigegeben":
            def fn(d):
                x = d["checkmk"].get(k)
                if x and x.get("status") != "freigegeben":
                    x["status"], x["in_test"], x["provided"] = "bereitgestellt", True, _iso()
                    _hist(x, "bereitgestellt", "für einen Rollback im Labor (Repo 1)" + (f" – {comment}" if comment
                                                                                       else ""), by)
            _update(fn)
            for p in profs:
                if p["id"] not in bad:
                    self.repo.ensure_checkmk_repo(p, TEST)
            self.log.ok(f"Checkmk {ver} liegt jetzt für einen Rollback in Repo 1 (bleibt mindestens "
                        f"{PROVIDE_DAYS} Tage, solange installiert immer)")
        else:
            where = "Repo 2" if st == "freigegeben" else "Repo 1"
            self.log.ok(f"Checkmk {ver} liegt schon in {where} – das Labor kann sie installieren")
        return True

    # ------------------------------------------------------------ Testergebnis
    def set_test(self, stream, key, ok, *, by=None, comment="", log_path=None, systems=None, running=False,
                 aborted=False):
        """Testergebnis eintragen (stream 'checkmk' mit key '<edition>:<version>' oder Profil mit Stand).
        running: Test beginnt (Status 'im_test'); aborted: Test konnte nicht durchgeführt werden
        (z. B. Labor nicht erreichbar) – der vorherige Status kommt zurück, kein Ergebnis."""
        res = {"time": _iso(), "by": by or who(), "ok": ok, "comment": comment, "log": str(log_path or ""),
               "systems": systems or []}
        found = []

        def fn(d):
            x = d["checkmk"].get(key) if stream == "checkmk" else d["os"].get(stream, {}).get(key)
            if not x:
                return
            found.append(True)
            if running:
                if x["status"] in OPEN and x["status"] != "im_test":
                    x["status_vor_test"] = x["status"]
                    x["status"] = "im_test"
                _hist(x, "im_test", comment, res["by"])
                return
            prev = x.pop("status_vor_test", None)
            if aborted:
                if x["status"] == "im_test":
                    x["status"] = prev if prev in OPEN else "neu"
                x["abort"] = {"time": res["time"], "reason": comment}
                _hist(x, "test_abgebrochen", comment, res["by"])
                return
            x["test"] = res
            x.pop("abort", None)
            if x["status"] in OPEN:
                x["status"] = "test_ok" if ok else "test_fehler"
            _hist(x, "test_ok" if ok else "test_fehler", comment, res["by"])
        if not self.dry:
            _update(fn)
        return bool(found) or self.dry

    # ------------------------------------------------------------ automatische Freigabe
    def auto_release(self):
        """Freigaben nach den Regeln (config 'release'). Liefert die Liste der freigegebenen Stände."""
        done = []
        rel = self.cfg["release"]
        pol = release_policy(self.cfg, "checkmk")
        d = data()
        for k, e in sorted(d["checkmk"].items(), key=lambda kv: vparse(kv[1]["version"]) or (0,)):
            if e["status"] not in ("neu", "test_ok") or e["edition"] != self.cfg["checkmk"]["edition"]:
                continue
            major = e.get("major") or (_branch(e["version"]) and _branch(_master_version(self.cfg))
                                       and _branch(e["version"]) > _branch(_master_version(self.cfg)))
            if major and rel.get("major_manual", True):
                continue
            mode = pol["mode"]
            if mode == "nach_test" and not self.lab_checkmk_possible():
                mode = pol.get("ohne_labor", "manuell")
            if mode == "manuell":
                continue
            if mode == "nach_test":
                if e["status"] != "test_ok":
                    continue
                ref = (e.get("test") or {}).get("time")
            else:
                ref = e["found"]
            if age_days(ref) < float(pol.get("wait_days", 0)):
                continue
            if self.release_checkmk(e["edition"], e["version"], by="automatisch", mode=mode, allow_untested=True):
                done.append(f"Checkmk {e['version']}")
        from .osupgrade import hidden_target
        for p in self.cfg["os_profiles"].values():
            if hidden_target(self.cfg, p["id"]):    # Ziel eines OS-Upgrades: kommt erst mit dessen Freigabe
                continue
            # erster Stand: nur wenn Repo 2 für dieses Betriebssystem sicher leer ist (nicht bloß gerade nicht
            # lesbar) und es noch nie eine Freigabe gab – sonst wäre das eine ungetestete Freigabe durch die Hintertür
            if not p.get("enabled", True) or self.repo.published_snapshot(p, PROD) != "":
                continue
            if any(x.get("release") for x in d["os"].get(p["id"], {}).values()):
                continue
            first = self.repo.current_snapshot(p, TEST)
            if first and self.release_os(p["id"], first, by="automatisch", mode="erststand", allow_untested=True,
                                         comment="erster Stand – ohne Stand in Repo 2 kann kein System Pakete laden"):
                done.append(f"{p['id']} {first} (erster Stand)")
        d = data()
        for pid, lst in d["os"].items():
            p = self.repo.profile(pid)
            if not p or hidden_target(self.cfg, pid):
                continue
            pol = release_policy(self.cfg, pid)
            mode = pol["mode"]
            if mode == "nach_test" and not self.has_lab(pid):
                mode = pol.get("ohne_labor", "manuell")
            if mode == "manuell":
                continue
            cur = self.repo.current_snapshot(p, PROD)
            cur_t = self.repo.snapshot_time(p, cur) if cur else ""
            cands = []
            for s, e in lst.items():
                if e.get("status") not in ("neu", "test_ok") or (self.repo.snapshot_time(p, s) or "") <= (cur_t or ""):
                    continue
                if mode == "nach_test" and e["status"] != "test_ok":
                    continue
                ref = (e.get("test") or {}).get("time") if mode == "nach_test" else e.get("found")
                if age_days(ref) >= float(pol.get("wait_days", 0)):
                    cands.append(s)
            if cands:
                best = max(cands, key=lambda s: self.repo.snapshot_time(p, s) or "")
                if self.release_os(pid, best, by="automatisch", mode=mode, allow_untested=True):
                    done.append(f"{pid} {best}")
        if not done:
            self.log.info("Automatische Freigabe: nichts fällig")
        return done

    # ------------------------------------------------------------ Aufbewahrung
    def _installed(self):
        """{(profil, edition, version, repo_kind)} – was auf den Systemen läuft, bleibt im Repo."""
        inv = load_state().get("inventory", {})
        from .config import master_target, repo_kind
        res = set()
        systems = list(self.cfg["customers"]) + list(self.cfg.get("lab_systems", []))
        if self.cfg["master"].get("host"):
            systems.append(master_target(self.cfg))
        for t in systems:
            i = inv.get(t["name"]) or {}
            if i.get("checkmk") and i.get("profile"):
                kind = TEST if t.get("role") == "labor" else repo_kind(t)
                res.add((i["profile"], i.get("edition"), vbase(i["checkmk"]), kind))
        return res

    def cleanup_checkmk(self):
        """Checkmk-Versionen je Repo auf die eingestellte Anzahl/Alter begrenzen. Liefert die Anzahl Änderungen."""
        ret = self.cfg["retention"]
        inst = self._installed()
        d = data()
        changes = []
        by_ed = {}
        for k, e in d["checkmk"].items():
            if e["status"] != "geloescht":
                by_ed.setdefault(e["edition"], []).append(e)
        for ed, lst in by_ed.items():
            lst.sort(key=lambda e: vparse(e["version"]) or (0,))
            # ---- Test-Repo
            r = ret["test"]
            in_test = [e for e in lst if in_repo1(e["edition"], e["version"])]
            keep = {e["version"] for e in in_test[-int(r["checkmk_versions"]):]} if int(r["checkmk_versions"]) else set()
            for e in in_test:
                v = e["version"]
                prot = e["status"] == "im_test" or any(x[1] == ed and x[2] == v and x[3] == TEST for x in inst) \
                    or (e["status"] == "bereitgestellt" and age_days(e.get("provided") or e["found"]) < PROVIDE_DAYS)
                too_old = int(r.get("max_age_days") or 0) and age_days(e["found"]) > int(r["max_age_days"]) \
                    and e is not in_test[-1]
                if not prot and (v not in keep or too_old):
                    changes.append(("test", ed, v))
            # ---- Freigabe-Repo
            r = ret["freigabe"]
            rel = [e for e in lst if e["status"] == "freigegeben"]
            keep = {e["version"] for e in rel[-int(r["checkmk_versions"]):]} if int(r["checkmk_versions"]) else set()
            mver = _master_version(self.cfg)
            for e in rel:
                v = e["version"]
                prot = v == mver or any(x[1] == ed and x[2] == v and x[3] == PROD for x in inst)
                too_old = int(r.get("max_age_days") or 0) and age_days((e.get("release") or {}).get("time")) > \
                    int(r["max_age_days"]) and e is not rel[-1]
                if not prot and (v not in keep or too_old):
                    changes.append(("freigabe", ed, v))
        for where, ed, v in changes:
            self.log.info(f"  Aufbewahrung: Checkmk {v} ({ed}) aus Repo {'1' if where == 'test' else '2'} entfernen")
        if self.dry:
            return len(changes)

        def fn(dd):
            for where, ed, v in changes:
                x = dd["checkmk"].get(cmk_key(ed, v))
                if not x:
                    continue
                if where == "test":
                    x["in_test"] = False
                    _hist(x, "test_entfernt", "Aufbewahrung Repo 1", "automatisch")
                else:
                    x["status"] = "archiviert"
                    _hist(x, "archiviert", "Aufbewahrung Repo 2", "automatisch")
        if changes:
            _update(fn)
        # Ablage: Dateien, die in keinem Repo mehr gebraucht werden (auch zurueckgezogene), loeschen
        d = data()
        deleted = set()
        for p in self.cfg["os_profiles"].values():
            gone = False
            for f in self.repo.checkmk_files(p):
                e = d["checkmk"].get(cmk_key(f["edition"], f["version"]))
                if e and e.get("in_test") is False and e["status"] != "freigegeben":
                    self.log.info(f"  {p['id']}: {f['file'].name} aus der Ablage gelöscht")
                    f["file"].unlink(missing_ok=True)
                    deleted.add(cmk_key(f["edition"], f["version"]))
                    gone = True
            if gone or changes:
                self.repo.ensure_checkmk_repo(p)
                if p["family"] == "apt":
                    self.repo.aptly("db", "cleanup", quiet=True)
        if not changes and not deleted:
            self.log.info("Checkmk-Pakete: nichts aufzuräumen")
        if deleted:
            def fn2(dd):
                for k in deleted:
                    e = dd["checkmk"].get(k)
                    if e and e["status"] != "geloescht":
                        e["status"] = "geloescht"
                        _hist(e, "geloescht", "Aufbewahrung – in keinem Repo mehr", "automatisch")
            _update(fn2)
        return len(changes) + len(deleted)

    def cleanup_os(self, p):
        """OS-Stände eines Profils je Repo auf die eingestellte Anzahl/Alter begrenzen. Liefert die Anzahl."""
        ret = self.cfg["retention"]
        pid = p["id"]
        cur = {TEST: self.repo.current_snapshot(p, TEST), PROD: self.repo.current_snapshot(p, PROD)}
        entries = data()["os"].get(pid, {})
        tkey = lambda s: self.repo.snapshot_time(p, s) or ""   # noqa: E731
        # ---- Test-Repo: neueste N Staende + aktueller + im Test
        r = ret["test"]
        tsnaps = sorted([s for s in self.repo.snapshots(p, TEST) if (entries.get(s) or {}).get("status", "neu") in OPEN],
                        key=tkey)               # Repo 1 haelt nur, was noch nicht freigegeben ist
        keep_t = set(tsnaps[-max(1, int(r["os_snapshots"])):]) | {cur[TEST]} | \
            {s for s, e in entries.items() if e.get("status") == "im_test"}
        if int(r.get("max_age_days") or 0):
            keep_t = {s for s in keep_t if s in (cur[TEST],) or
                      age_days((entries.get(s) or {}).get("found") or _iso()) <= int(r["max_age_days"])
                      or entries.get(s, {}).get("status") == "im_test"}
        # ---- Freigabe-Repo: neueste N freigegebene + aktueller
        r = ret["freigabe"]
        rel = sorted([s for s, e in entries.items() if e.get("status") == "freigegeben"] +
                     ([cur[PROD]] if cur[PROD] else []), key=tkey)
        rel = list(dict.fromkeys(rel))
        keep_p = set(rel[-max(1, int(r["os_snapshots"])):]) | {cur[PROD]}
        if int(r.get("max_age_days") or 0):
            keep_p = {s for s in keep_p if s == cur[PROD] or
                      age_days(((entries.get(s) or {}).get("release") or {}).get("time") or _iso())
                      <= int(r["max_age_days"])}
        keep_t.discard(None)
        keep_p.discard(None)
        dropped = []
        if p["family"] == "apt":
            for s in self.repo.snapshots(p, TEST):
                if s not in keep_t and s not in keep_p:
                    if self.repo.drop_os_snapshot(p, s, TEST):
                        dropped.append(s)
        else:
            for kind, keep in ((TEST, keep_t), (PROD, keep_p)):
                for s in self.repo.snapshots(p, kind):
                    if s not in keep and self.repo.drop_os_snapshot(p, s, kind):
                        dropped.append(f"{s} ({kind})")
        if not self.dry:
            exists = set(self.repo.snapshots(p, TEST)) | set(self.repo.snapshots(p, PROD))

            def fn(d):
                lst = d["os"].get(pid, {})
                for s, e in lst.items():
                    if s not in keep_t and e.get("in_test", True):
                        e["in_test"] = False
                    if e.get("status") == "freigegeben" and s not in keep_p:
                        e["status"] = "archiviert"
                        _hist(e, "archiviert", "Aufbewahrung Repo 2", "automatisch")
                    if s not in exists and e.get("status") != "geloescht":
                        e["status"] = "geloescht"
                        _hist(e, "geloescht", "Aufbewahrung", "automatisch")
                for s in [s for s, e in lst.items()       # geloeschte Eintraege nach 60 Tagen vergessen
                          if e.get("status") == "geloescht" and age_days(e.get("found")) > 60]:
                    lst.pop(s, None)
            _update(fn)
        if dropped:
            self.log.info(f"{pid}: {len(dropped)} alte Stände entfernt")
        self.repo.remember_snapshots()
        return len(dropped)

    def cleanup_all(self):
        n = sum(self.cleanup_os(p) for p in self.repo.profiles(only_used=False))
        if self.cfg["checkmk"].get("repo_cleanup", True):
            n += self.cleanup_checkmk()
        return n

    # ------------------------------------------------------------ Umstellung auf zwei Repos (einmalig)
    def migrate(self):
        """Ab 0.4.7: das bisherige Repo wird zum Freigabe-Repo, das Test-Repo wird angelegt und befüllt.
        Ab 0.5.1: Repo 1 enthält nur noch, was nicht freigegeben ist (siehe _migrate_repo1)."""
        st = load_state()
        if self.dry:
            return True
        if st.get("freigaben_migrated"):
            return self._migrate_repo1()
        return self._migrate_two_repos() and self._migrate_repo1()

    def _migrate_repo1(self):
        """Einmalig ab 0.5.1: Freigegebenes aus Repo 1 entfernen (Checkmk und OS)."""
        if load_state().get("repo1_nur_neues"):
            return True
        self.log.step("Umstellung: Repo 1 enthält ab jetzt nur noch Neues, das noch nicht freigegeben ist")

        def fn(d):
            for e in d["checkmk"].values():
                if e.get("status") not in OPEN:
                    e["in_test"] = False
        _update(fn)
        ok = True
        for p in self.cfg["os_profiles"].values():
            ok = self.repo.ensure_checkmk_repo(p, TEST) and ok
            cur = self.repo.current_snapshot(p, TEST)
            e = (data()["os"].get(p["id"]) or {}).get(cur) if cur else None
            if cur and (not e or e.get("status") not in OPEN):
                ok = self.repo.publish_empty(p, TEST) and ok

                def gone(d, pid=p["id"], s=cur):
                    x = d["os"].get(pid, {}).get(s)
                    if x:
                        x["in_test"] = False
                _update(gone)
        self.repo.remember_snapshots()
        if ok:
            update_state(lambda s: s.update({"repo1_nur_neues": _iso()}))
            self.log.ok("Repo 1 bereinigt – Freigegebenes liegt nur noch in Repo 2")
        return ok

    def _migrate_two_repos(self):
        self.log.step("Umstellung auf Repo 1 (Test) und Repo 2 (Freigabe) (einmalig)")
        if not keys.ensure_test_key(self.cfg, self.log):
            self.log.err("Ohne Schlüssel für Repo 1 ist die Umstellung nicht möglich")
            return False
        from . import config as _config
        if not os.environ.get("UMC_NO_SAVE"):
            cfg_disk = _config.load() or self.cfg
            cfg_disk["repo"]["test_gpg_key"] = self.cfg["repo"]["test_gpg_key"]
            _config.save(cfg_disk)
        self.repo.export_key(TEST)
        inv_ver = _master_version(self.cfg)

        def fn(d):
            for p in self.cfg["os_profiles"].values():
                # Checkmk: alles, was bisher veroeffentlicht war, ist freigegeben
                for f in self.repo.checkmk_files(p):
                    k = cmk_key(f["edition"], f["version"])
                    e = d["checkmk"].setdefault(k, {"edition": f["edition"], "version": f["version"], "found": _iso(),
                                                    "status": "freigegeben", "files": {}, "in_test": True,
                                                    "test": None, "release": {"time": _iso(), "by": "automatisch",
                                                                              "mode": "uebernommen",
                                                                              "comment": "Stand vor 0.4.7"}})
                    e["files"][p["id"]] = {"name": f["file"].name, "sha256": sha256(f["file"])}
                    if not e.get("history"):
                        _hist(e, "freigegeben", "übernommen aus dem bisherigen Repo", "automatisch")
                # OS: der bisher veroeffentlichte Stand ist freigegeben
                cur = self.repo.current_snapshot(p, PROD)
                if cur:
                    lst = d["os"].setdefault(p["id"], {})
                    e = lst.setdefault(cur, {"profile": p["id"], "snapshot": cur, "found": _iso(), "in_test": True,
                                             "summary": {}, "test": None})
                    e["status"] = "freigegeben"
                    e["release"] = {"time": _iso(), "by": "automatisch", "mode": "uebernommen",
                                    "comment": "Stand vor 0.4.7"}
                    _hist(e, "freigegeben", "übernommen aus dem bisherigen Repo", "automatisch")
        _update(fn)
        ok = True
        for p in self.cfg["os_profiles"].values():
            cur = self.repo.current_snapshot(p, PROD)
            if p["family"] != "apt" and cur and not (self.repo.pub(TEST) / "rpm" / p["id"] / "snapshots" / cur).exists():
                src = self.repo.pub(PROD) / "rpm" / p["id"] / "snapshots" / cur
                dest = self.repo.pub(TEST) / "rpm" / p["id"] / "snapshots" / cur
                dest.parent.mkdir(parents=True, exist_ok=True)
                from .common import run
                run(["cp", "-al", str(src), str(dest)], self.log)
                self.repo._sign_repomd(dest, TEST)
                self.repo._sign_repomd(src, PROD)
            if cur and not self.repo.current_snapshot(p, TEST):
                ok = self.repo.publish_os(p, cur, TEST) and ok
            ok = self.repo.ensure_checkmk_repo(p) and ok
        if ok:
            update_state(lambda s: s.update({"freigaben_migrated": _iso()}))
            self.log.ok("Repo 1 (Test) angelegt; bisheriger Inhalt gilt als freigegeben (Repo 2)")
            if inv_ver:
                self.log.info(f"  Checkmk-Version des Masters: {inv_ver}")
        return ok

    # ------------------------------------------------------------ Uebersicht
    def overview(self):
        """Daten für Menü, CLI und Weboberfläche."""
        d = data()
        cm = sorted(d["checkmk"].values(), key=lambda e: (e["edition"], vparse(e["version"]) or (0,)), reverse=True)
        os_ = {}
        for pid, lst in d["os"].items():
            p = self.repo.profile(pid)
            if not p:
                continue
            os_[pid] = sorted(lst.values(), key=lambda e: self.repo.snapshot_time(p, e["snapshot"]) or "",
                              reverse=True)
        pol = {"checkmk": release_policy(self.cfg, "checkmk")}
        for pid in self.cfg["os_profiles"]:
            pol[pid] = release_policy(self.cfg, pid)
            pol[pid]["lab"] = self.has_lab(pid)
        pol["checkmk"]["lab"] = self.lab_checkmk_possible()
        return {"checkmk": cm, "os": os_, "policy": pol,
                "current": {pid: {"test": self.repo.current_snapshot(p, TEST),
                                  "freigabe": self.repo.current_snapshot(p, PROD)}
                            for pid, p in self.cfg["os_profiles"].items()}}


def forget_checkmk(repo, edition, ver, pid):
    """Nach dem Löschen einer Datei: Profil aus dem Eintrag entfernen (ohne Dateien -> 'gelöscht')."""
    if repo.dry:
        return

    def fn(d):
        e = d["checkmk"].get(cmk_key(edition, ver))
        if not e:
            return
        e.get("files", {}).pop(pid, None)
        if not e.get("files"):
            e["status"] = "geloescht"
            _hist(e, "geloescht", "manuell gelöscht")
    _update(fn)


def short_status(e):
    s = STATUS.get(e.get("status"), e.get("status") or "?")
    if e.get("status") == "freigegeben" and e.get("release"):
        r = e["release"]
        by = r.get("by")
        s += f" {_de_date(r.get('time'))} · {MODE_TEXT.get(r.get('mode'), r.get('mode'))}" + \
            (f" · {by}" if by and by != "automatisch" else "")
    elif e.get("test") and e.get("status") in ("test_ok", "test_fehler"):
        s += f" {_de_date(e['test'].get('time'))}"
    return s


def _de_date(iso):
    """'2026-12-15T07:25:00' -> '15.12.2026'"""
    d = (iso or "")[:10]
    return f"{d[8:10]}.{d[5:7]}.{d[0:4]}" if len(d) == 10 and d[4] == "-" else d


def summary_text(e):
    s = e.get("summary") or {}
    if not s or not s.get("base"):
        return ""
    t = f"{s.get('changed', 0)} geändert, {s.get('added', 0)} neu, {s.get('removed', 0)} entfernt"
    return t + (", neuer Kernel" if s.get("kernel") else "")


def fmt_snapshot(name):
    m = re.search(r"(\d{8})-(\d{4,6})$", name or "")
    if not m:
        return name or "–"
    d, t = m.groups()
    return f"{d[6:8]}.{d[4:6]}.{d[:4]} {t[:2]}:{t[2:4]}"
