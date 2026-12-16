"""Labortest: neue Checkmk-Versionen und OS-Stände aus dem Test-Repo auf den Labor-Systemen technisch prüfen.

Labor-Systeme sind VMs wie die Kunden (Menü 2 -> l). Sie bekommen alles aus dem Test-Repo und werden nie im
Wartungsfenster aktualisiert, sondern nur hier. Was getestet wurde, bleibt im Labor installiert – für die eigene
Prüfung (Browser, SSH). Die nächste neue Version wird darüber installiert.

Checkmk-Version V
  1. Labor-Systeme mit Site, für deren Betriebssystem V in Repo 1 liegt
  2. Ausgangsstand (Einstellung labtest.start):
     "labor" (Standard): der im Labor installierte Stand. Nur wenn das Labor schon auf V oder neuer steht, wird es
       vorher zurückgesetzt (Produktivstand, sonst ältere Version mit Backup). Steht es unter dem Produktivstand
       (neues Labor-System), wird es erst auf den Produktivstand gebracht.
     "produktiv": immer vom Produktivstand (neueste freigegebene Version des Zweigs bzw. Version des Masters) aus.
     Vom Produktivstand bleibt ein Basis-Backup im Labor (~/updatemanager-backups/basis/).
  3. Update genau wie im Wartungsfenster (Backup, Paket aus dem Test-Repo mit Signaturprüfung, omd update,
     Rollback bei Fehler)
  4. Technische Prüfung: alle Dienste der Site laufen, Version stimmt, Weboberfläche antwortet,
     optional REST-API der Labor-Site. Schlägt sie fehl, geht die Site zurück auf den Stand vor dem Update
     (labtest.rollback).
OS-Stand S
  1. Labor-Systeme mit diesem Betriebssystem
  2. S in Repo 1 veröffentlichen, falls es nicht der aktuelle Stand ist (danach zurück)
  3. OS-Update genau wie im Wartungsfenster (mit Neustart), danach: keine offenen Updates, Site läuft,
     Weboberfläche antwortet
Ergebnis: release.set_test -> 'test_ok' / 'test_fehler'; konnte nicht getestet werden (Labor nicht erreichbar,
Rücksetzen unmöglich), bleibt der Status unverändert ('test_abgebrochen' in der Historie).
Von Hand: reset() setzt die Labor-Site auf eine ältere Version (z. B. nach eigenen Tests),
reset_os() das Betriebssystem auf einen älteren Stand derselben Major-Version.
"""
import datetime as _dt
import re

from .common import load_state, now, stamp, vbase, vparse
from .config import release_policy
from .keys import PROD, TEST
from .release import (STATUS, Releases, _branch, age_days, baseline, cmk_key, data, production_versions,
                      register_os)

WEB_OK = ("200", "301", "302", "303", "401")
BASIS_DIR = "~/updatemanager-backups/basis"
STALE_H = 12        # 'im Labortest' laenger als so viele Stunden = unterbrochen


def effective_mode(cfg, stream, entry, has_lab=True):
    """Freigabe-Regel, die für diesen Stand tatsächlich gilt (ohne Labor, Major-Versionen)."""
    pol = release_policy(cfg, stream)
    mode = pol["mode"]
    if mode == "nach_test" and not has_lab:
        mode = pol.get("ohne_labor", "manuell")
    if stream == "checkmk" and entry.get("major") and cfg["release"].get("major_manual", True):
        mode = "manuell"
    return mode


def next_step(cfg, stream, entry, has_lab=True):
    """Was als Nächstes passiert – ein Satz für Menü, Weboberfläche und Teams."""
    st = entry.get("status")
    if st == "freigegeben":
        return "Freigegeben."
    if st == "test_fehler":
        return "Wird nicht automatisch freigegeben. Ursache im Log prüfen, dann erneut testen oder bewusst ohne Test freigeben."
    pol = release_policy(cfg, stream)
    mode = effective_mode(cfg, stream, entry, has_lab)
    wait = int(pol.get("wait_days", 0) or 0)
    if mode == "manuell":
        if st == "test_ok":
            return "Bereit für deine Prüfung im Labor und die Freigabe (von Hand)."
        return "Wartet auf deine Freigabe (von Hand)."
    if mode == "nach_test" and st != "test_ok":
        return "Wird nach bestandenem Labortest automatisch freigegeben" + (f" (+ {wait} Tag(e) Wartezeit)." if wait else ".")
    ref = (entry.get("test") or {}).get("time") if mode == "nach_test" else entry.get("found")
    try:
        due = _dt.datetime.fromisoformat(ref) + _dt.timedelta(days=float(wait))
    except (TypeError, ValueError):
        due = now()
    if due <= now():
        return "Wird beim nächsten Repo-Sync bzw. Wartungslauf automatisch freigegeben."
    return f"Wird am {due:%d.%m.%Y um %H:%M} automatisch freigegeben ({wait} Tag(e) Wartezeit)."


class LabTest:
    def __init__(self, upd):
        self.upd, self.cfg, self.log = upd, upd.cfg, upd.log
        self.remote, self.repo, self.dry = upd.remote, upd.repo, upd.dry
        self.rel = Releases(self.repo)
        self.lt = self.cfg["labtest"]
        self.done = []          # [(titel, ok|None)] fuer Zusammenfassung

    # ============================================================ Auswahl
    def _labs(self, pid=None, need_site=False):
        """[(system, info)] der erreichbaren Labor-Systeme (optional nur mit Betriebssystem pid) und
        Liste der nicht erreichbaren."""
        res, down = [], []
        for t in self.upd.labs():
            if need_site and not t.get("site"):
                continue
            info = self.upd.detect(t)
            if not info:
                down.append(t["name"])
                continue
            if pid and info.get("profile") != pid:
                continue
            res.append((t, info))
        return res, down

    def recover_stale(self):
        """Tests, die beim Absturz/Abbruch auf 'im Labortest' hängen geblieben sind, freigeben."""
        d = data()
        items = [("checkmk", k, e) for k, e in d["checkmk"].items()] + \
            [(pid, s, e) for pid, lst in d["os"].items() for s, e in lst.items()]
        for stream, key, e in items:
            if e.get("status") != "im_test":
                continue
            started = next((h["time"] for h in reversed(e.get("history", [])) if h.get("event") == "im_test"), None)
            if age_days(started) * 24 > STALE_H:
                self.rel.set_test(stream, key, False, aborted=True, by="automatisch",
                                  comment="Labortest wurde unterbrochen (kein Ergebnis)")

    # ============================================================ Checkmk
    def checkmk(self, ver, edition=None, start=None, notify=True):
        """Checkmk-Version im Labor testen. True = bestanden, False = fehlgeschlagen, None = nicht getestet.
        start: "labor" (ab dem installierten Stand) oder "produktiv" (vorher auf den Produktivstand)."""
        ed = edition or self.cfg["checkmk"]["edition"]
        start = start or self.lt.get("start", "labor")
        key = cmk_key(ed, ver)
        e = data()["checkmk"].get(key)
        title = f"Checkmk {ver}"
        if not e or e.get("status") == "geloescht":
            self.log.err(f"Labortest: Checkmk {ver} ({ed}) ist nicht in Repo 1")
            return None
        self.log.step(f"Labortest Checkmk {ver} ({ed})")
        labs, down = self._labs(need_site=True)
        fit = [(t, i) for t, i in labs if i.get("profile") in e.get("files", {})]
        for t, i in labs:
            if (t, i) not in fit:
                self.log.info(f"  {t['name']}: {i.get('label')} – kein Paket für dieses Betriebssystem, übersprungen")
        if not fit:
            why = "kein passendes Labor-System mit Site" + (f" (nicht erreichbar: {', '.join(down)})" if down else "")
            self.log.warn(f"Labortest {title}: {why}")
            if down:
                self._abort("checkmk", key, e, title, why, notify)
            return None
        names = ", ".join(t["name"] for t, _ in fit)
        self.rel.set_test("checkmk", key, False, running=True, comment=f"Labortest auf {names}")
        base = baseline(self.cfg, ed, ver)
        self.log.info(f"  Produktivstand: {base or 'unbekannt'} · Ausgangsstand: "
                      + ("Produktivstand" if start == "produktiv" else "der im Labor installierte Stand"))
        rows = []
        for t, info in fit:
            st, msg = self.upd._safe(self._checkmk_one, t, info, ed, ver, base, start)
            rows.append({"name": t["name"], "ok": st, "msg": msg})
            (self.log.ok if st is True else self.log.err if st is False else self.log.warn)(f"  {t['name']}: {msg}")
        return self._finish("checkmk", key, title, rows, down, notify)

    def _checkmk_one(self, t, info, ed, ver, base, start):
        from .lab import Lab
        name = t["name"]
        cur = vbase(info.get("checkmk") or "")
        if not cur:
            return None, f"Site {t['site']} nicht gefunden"
        if info.get("edition") != ed:
            return None, f"Edition der Labor-Site ist {info.get('edition')}, eingestellt ist {ed}"
        prof = self.cfg["os_profiles"].get(info.get("profile"))
        steps = []
        # ---- 1. Ausgangsstand herstellen
        back, why = None, ""
        if start == "produktiv" and base and vparse(cur) > vparse(base):
            back, why = base, "Produktivstand"
        elif vparse(cur) >= vparse(ver):
            back, why = self._older_start(t, ver, base), f"Labor stand schon auf {cur}"
            if not back:
                return None, (f"Labor steht schon auf {cur} – kein älterer Stand zum Zurücksetzen bekannt "
                              f"(kein Produktivstand, kein Backup)")
        if back:
            self.log.step(f"Labor {name}: auf {back} zurücksetzen ({why})")
            r = Lab(self.upd).checkmk_back(t, back, fetch=False)
            if r[0] is not True:
                return None, f"Rücksetzen auf {back} nicht möglich: {r[1]}"
            cur = back
            steps.append(f"auf {back} zurückgesetzt ({why})")
        elif base and vparse(cur) < vparse(base) and prof and base in self.repo.available_versions(prof, TEST):
            self.log.step(f"Labor {name}: erst auf den Produktivstand {base} bringen")
            r = self.upd.checkmk_update_site(t, base, allow_major=True)
            if r[0] is not True:
                return None, f"Ausgangsstand {base} nicht herstellbar: {r[1]}"
            cur = base
            steps.append(f"auf Produktivstand {base} gebracht")
        if base and cur == base:
            self._basis_backup(t, cur, ed)
        # ---- 2. Update wie im Wartungsfenster
        self.log.step(f"Labortest {name}: Checkmk {cur} -> {ver}")
        st, msg = self.upd.checkmk_update_site(t, ver, allow_major=True)
        if st is not True:
            return False, "; ".join(steps + [f"Update {cur} -> {ver} fehlgeschlagen: {msg} "
                                             f"(automatischer Rollback auf {cur})"])
        steps.append(f"Update {cur} -> {ver} OK")
        # ---- 3. Technische Pruefung
        ok, checks = self._site_checks(t, ver)
        steps += checks
        if ok:
            return True, "; ".join(steps)
        if self.lt.get("rollback", True) and not self.dry:
            self.log.step(f"Labor {name}: technische Prüfung fehlgeschlagen – zurück auf {cur}")
            r = Lab(self.upd).checkmk_back(t, cur, fetch=False)
            steps.append(f"zurück auf {cur}" if r[0] is True else f"Zurücksetzen auf {cur} fehlgeschlagen: {r[1]} "
                         "– Site bitte von Hand prüfen")
        return False, "; ".join(steps)

    def _older_start(self, t, ver, base):
        """Ausgangsstand, wenn das Labor schon auf 'ver' oder neuer steht: Produktivstand, sonst die neueste ältere
        Version, von der im Labor ein Backup liegt."""
        if base:
            return base
        from .lab import Lab
        older = sorted((v for v in Lab(self.upd).backups(t) if vparse(v) and vparse(v) < vparse(ver)), key=vparse)
        return older[-1] if older else None

    # ============================================================ Labor von Hand zuruecksetzen
    def reset(self, only=None, target="vorher"):
        """Labor-Site(s) auf eine ältere Checkmk-Version setzen. target: "vorher" (nächstältere Version mit Backup
        im Labor, z. B. der Stand vor dem letzten Labortest), "produktiv" oder eine Version. True/False/None."""
        from .lab import Lab
        ed = self.cfg["checkmk"]["edition"]
        labs, down = self._labs(need_site=True)
        if only:
            unknown = [n for n in only if n not in {t["name"] for t in self.upd.labs()}]
            if unknown:
                self.log.err(f"Kein Labor-System: {', '.join(unknown)}")
                return False
            labs = [(t, i) for t, i in labs if t["name"] in only]
            down = [n for n in down if n in only]
        for n in down:
            self.log.err(f"{n}: nicht erreichbar")
        if not labs:
            if not down:
                self.log.warn("Kein Labor-System mit Site")
            return None if not down else False
        ok = True
        for t, info in labs:
            cur = vbase(info.get("checkmk") or "")
            if not cur:
                self.log.warn(f"{t['name']}: Site {t['site']} nicht gefunden")
                ok = False
                continue
            if target == "vorher":
                older = sorted((v for v in Lab(self.upd).backups(t) if vparse(v) and vparse(v) < vparse(cur)),
                               key=vparse)
                tv = older[-1] if older else None
                if not tv:
                    self.log.err(f"{t['name']}: kein Backup einer älteren Version als {cur} im Labor")
                    ok = False
                    continue
            elif target == "produktiv":
                tv = baseline(self.cfg, ed, cur)
                if not tv:
                    self.log.err(f"{t['name']}: kein Produktivstand älter als {cur} bekannt")
                    ok = False
                    continue
            else:
                tv = target
            self.log.step(f"Labor {t['name']}: Checkmk {cur} -> {tv} (von Hand)")
            prof = self.cfg["os_profiles"].get(info.get("profile"))
            if prof and vparse(tv) and vparse(tv) < vparse(cur) and tv not in self.repo.available_versions(prof, TEST):
                self.log.info(f"{t['name']}: Checkmk {tv} liegt in keinem Repo – wird beim Hersteller geladen "
                              "(Signatur geprüft) und für den Rollback in Repo 1 bereitgestellt")
                if not self.rel.provide_checkmk(tv, [prof], comment=f"Labor zurücksetzen ({t['name']})"):
                    self.log.err(f"  {t['name']}: Checkmk {tv} nicht ladbar – Zurücksetzen nicht möglich")
                    ok = False
                    continue
            st, msg = self.upd._safe(lambda t2, v: Lab(self.upd).checkmk_back(t2, v, fetch=False), t, tv)
            (self.log.ok if st is True else self.log.err if st is False else self.log.warn)(f"  {t['name']}: {msg}")
            ok = ok and st is True
        return ok

    def reset_os(self, only=None, target="produktiv"):
        """Betriebssystem der Labor-Systeme auf einen älteren Stand derselben Major-Version setzen.
        target: "produktiv" (Stand in Repo 2) oder der Name eines Stands. apt: alle Pakete des Stands auf dessen
        Version (auch Downgrades; der Stand liegt dafür kurz in Repo 1). dnf/zypper: nur der Produktivstand
        (distro-sync bzw. dup aus Repo 2). Eine ältere Major-Version (z. B. zurück auf Ubuntu 24.04) geht nur über
        einen Snapshot der VM. True/False/None."""
        labs, down = self._labs()
        if only:
            unknown = [n for n in only if n not in {t["name"] for t in self.upd.labs()}]
            if unknown:
                self.log.err(f"Kein Labor-System: {', '.join(unknown)}")
                return False
            labs = [(t, i) for t, i in labs if t["name"] in only]
            down = [n for n in down if n in only]
        for n in down:
            self.log.err(f"{n}: nicht erreichbar")
        if not labs:
            return None if not down else False
        ok = True
        for t, info in labs:
            st, msg = self.upd._safe(lambda t2, i=info: self._reset_os_one(t2, i, target), t)
            (self.log.ok if st is True else self.log.err if st is False else self.log.warn)(f"  {t['name']}: {msg}")
            ok = ok and st is not False
        return ok

    def _reset_os_one(self, t, info, target):
        from .common import record
        name = t["name"]
        p = self.cfg["os_profiles"].get(info.get("profile"))
        if not p:
            return False, f"Betriebssystem {info.get('label')} hat kein Profil"
        prod = self.repo.current_snapshot(p, PROD)
        snap = prod if target == "produktiv" else target
        if not snap:
            return False, f"{p['label']}: kein Stand in Repo 2 (Produktivstand)"
        self.log.step(f"Labor {name}: Betriebssystem auf Stand {snap} ({p['label']})")
        if p["family"] != "apt":
            if snap != prod:
                return None, "bei dnf/zypper nur zurück auf den Produktivstand (Repo 2) möglich"
            names = [r["name"] for r in p.get("repos", []) if r.get("enabled", True)]
            cmd = ("sudo dnf -y --refresh distro-sync " + " ".join(f"--repo=umc-{n}" for n in names)
                   if p["family"] == "dnf" else
                   "sudo zypper --non-interactive dup --allow-downgrade " + " ".join(f"--from umc-{n}" for n in names))
            rc, _ = self.remote.run(t, cmd, tunnel=True, timeout=3600)
            if rc:
                return False, f"Zurücksetzen fehlgeschlagen (rc {rc})"
            msg = f"Betriebssystem auf den Produktivstand {snap} gesetzt"
        else:
            if snap not in self.repo.snapshots(p, TEST):
                return False, f"Stand {snap} gibt es nicht mehr (Aufbewahrung) – älteren Stand oder Produktivstand wählen"
            want = self.repo.snapshot_packages(p, snap)
            if not want:
                return False, f"Paketliste von {snap} nicht lesbar"
            rc, out = self.remote.out(t, "dpkg-query -W -f='${Package} ${Version}\\n'", timeout=120)
            have = dict(ln.split(" ", 1) for ln in out.splitlines() if " " in ln) if rc == 0 else {}
            if not have:
                return False, "installierte Pakete nicht lesbar"
            todo = sorted(f"{n}={v}" for n, v in want.items() if n in have and have[n] != v)
            if not todo:
                return True, f"steht schon auf Stand {snap}"
            cur_test = self.repo.published_snapshot(p, TEST)
            if cur_test is None:
                return False, "Repo 1 gerade nicht lesbar (aptly belegt?) – später erneut versuchen"
            switched = snap != cur_test
            try:
                if switched and not self.repo.publish_os(p, snap, TEST):
                    return False, f"Stand {snap} nicht in Repo 1 veröffentlichbar"
                self.log.info(f"{name}: {len(todo)} Pakete auf die Version von {snap} setzen (auch Downgrades)")
                boot = self.upd._boot_id(t)
                rc, _ = self.remote.run(t, "export DEBIAN_FRONTEND=noninteractive; sudo apt-get -q update && "
                                           "sudo apt-get -q -y --allow-downgrades -o Dpkg::Options::=--force-confdef "
                                           "-o Dpkg::Options::=--force-confold install " + " ".join(todo),
                                        tunnel=True, timeout=3600)
            finally:
                if switched:                        # Repo 1 wieder wie vorher
                    if cur_test:
                        self.repo.publish_os(p, cur_test, TEST)
                    else:
                        self.repo.publish_empty(p, TEST)
            if rc:
                return False, f"Zurücksetzen fehlgeschlagen (apt rc {rc}) – Log prüfen"
            msg = f"{len(todo)} Pakete auf Stand {snap} gesetzt"
            if self.remote.out(t, "test -f /var/run/reboot-required")[0] == 0:
                self.remote.run(t, "sudo reboot", quiet=True, timeout=30)
                if not self.dry and not self.upd._wait_reboot(t, boot):
                    return False, msg + "; nach dem Neustart nicht erreichbar"
                msg += ", neu gestartet"
        if not self.dry:
            self.upd.detect(t, pending=True)
        record(name, "lab", True, f"OS zurückgesetzt: {msg}")
        return True, msg

    def _basis_backup(self, t, ver, ed):
        """Einmal je Produktivstand ein Backup im Labor behalten (zum Zurücksetzen, auch über Zweige)."""
        site = t["site"]
        rc, out = self.remote.out(t, f"ls -1 {BASIS_DIR}/{site}_*.tar.gz 2>/dev/null; true")
        files = out.split() if rc == 0 else []
        if not any(re.search(rf"/{re.escape(site)}_{re.escape(ver)}_\d{{8}}-\d{{6}}\.tar\.gz$", f) for f in files):
            self.log.info(f"{t['name']}: Basis-Backup des Produktivstands {ver} anlegen")
            self.remote.run(t, f"mkdir -p {BASIS_DIR} && sudo omd backup -N {site} - > "
                               f"{BASIS_DIR}/{site}_{ver}_{stamp()}.tar.gz", timeout=3600)
        keep = production_versions(self.cfg, ed) | {ver}
        old = [f for f in files if (m := re.search(rf"/{re.escape(site)}_(\d+\.\d+\.\d+(?:p\d+)?)_", f))
               and m.group(1) not in keep]
        if old:
            self.remote.run(t, "rm -f " + " ".join(old), quiet=True)

    # ============================================================ OS
    def os(self, pid, snap=None, reset=False, notify=True):
        """OS-Stand im Labor testen. True = bestanden, False = fehlgeschlagen, None = nicht getestet."""
        p = self.repo.profile(pid)
        if not p:
            self.log.err(f"Labortest: unbekanntes Betriebssystem-Profil {pid}")
            return None
        cur_test = self.repo.published_snapshot(p, TEST)
        if cur_test is None:
            self.log.err(f"Labortest: Repo 1 von {pid} gerade nicht lesbar (aptly belegt?) – später erneut versuchen")
            return None
        cur_test = cur_test or None
        snap = snap or cur_test
        if not snap or snap not in self.repo.snapshots(p, TEST):
            self.log.err(f"Labortest: {pid} hat keinen Stand {snap or ''} in Repo 1")
            return None
        e = data()["os"].get(pid, {}).get(snap)
        if not e:
            register_os(self.repo, pid, snap)
            e = data()["os"].get(pid, {}).get(snap) or {"status": "neu", "snapshot": snap}
        title = f"{p.get('label', pid)} – Stand {snap}"
        self.log.step(f"Labortest {title}")
        labs, down = self._labs(pid=pid)
        if not labs:
            why = f"kein Labor-System mit {p.get('label', pid)}" + (f" (nicht erreichbar: {', '.join(down)})"
                                                                     if down else "")
            self.log.warn(f"Labortest {title}: {why}")
            if down:
                self._abort(pid, snap, e, title, why, notify)
            return None
        self.rel.set_test(pid, snap, False, running=True,
                          comment="Labortest auf " + ", ".join(t["name"] for t, _ in labs))
        switched = snap != cur_test
        rows = []
        try:
            if switched:
                self.log.info(f"{pid}: Stand {snap} für den Test in Repo 1 veröffentlichen")
                if not self.repo.publish_os(p, snap, TEST):
                    rows = [{"name": t["name"], "ok": None, "msg": "Stand nicht veröffentlichbar"} for t, _ in labs]
                    return self._finish(pid, snap, title, rows, down, notify)
            for t, info in labs:
                st, msg = self.upd._safe(self._os_one, t, info, reset)
                rows.append({"name": t["name"], "ok": st, "msg": msg})
                (self.log.ok if st is True else self.log.err if st is False else self.log.warn)(f"  {t['name']}: {msg}")
        finally:
            if switched:                            # Repo 1 wieder so wie vorher (ggf. leer)
                if cur_test:
                    self.repo.publish_os(p, cur_test, TEST)
                else:
                    self.repo.publish_empty(p, TEST)
        return self._finish(pid, snap, title, rows, down, notify)

    def _os_one(self, t, info, reset):
        steps = []
        if reset:
            from .lab import Lab
            r = Lab(self.upd).os_back(t)
            steps.append(r[1])
        st, msg = self.upd.os_update_host(t)
        if st is not True:
            return False, "; ".join(steps + [f"OS-Update fehlgeschlagen: {msg}"])
        steps.append(f"OS-Update OK ({msg})")
        if self.dry:
            return True, "; ".join(steps + ["[DRY-RUN] Zusatzprüfungen übersprungen"])
        ok = True
        after = self.upd.detect(t, pending=True)
        if not after:
            return False, "; ".join(steps + ["nach dem Update nicht mehr erreichbar"])
        if after.get("pending"):
            ok = False
            steps.append(f"{after['pending']} Updates sind danach noch offen")
        elif after.get("pending") == 0:
            steps.append("keine offenen Updates")
        if t.get("site"):
            good, checks = self._site_checks(t, None)
            ok = ok and good
            steps += checks
        return ok, "; ".join(steps)

    # ============================================================ Pruefungen
    def _site_checks(self, t, ver):
        if self.dry:
            return True, ["[DRY-RUN] Zusatzprüfungen übersprungen"]
        site, ok, res = t["site"], True, []
        rc, out = self.remote.out(t, f"sudo omd status -b {site}", timeout=120)
        if rc == 0:
            res.append("alle Dienste der Site laufen")
        else:
            ok = False
            bad = [ln.split()[0] for ln in out.splitlines()
                   if len(ln.split()) == 2 and ln.split()[0] != "OVERALL" and ln.split()[1] != "0"]
            res.append("Dienste laufen nicht: " + (", ".join(bad) or f"omd status rc {rc}"))
        if ver:
            v = vbase(self.upd.site_version(t) or "")
            if v != ver:
                ok = False
                res.append(f"Site-Version {v or '?'} statt {ver}")
        if self.lt.get("web_check", True):
            code = self._web(t)
            if code in WEB_OK:
                res.append(f"Weboberfläche antwortet (HTTP {code})")
            else:
                ok = False
                res.append(f"Weboberfläche antwortet nicht (HTTP {code})")
        if t.get("api_url"):
            from .cmkapi import CheckmkAPI
            v2, err = CheckmkAPI(t, self.log, self.dry).version()
            if err or (ver and vbase(v2 or "") != ver):
                ok = False
                res.append(f"REST-API: {err or 'Version ' + str(v2)}")
            else:
                res.append(f"REST-API antwortet ({v2})")
        return ok, res

    def _web(self, t):
        """HTTP-Status der Anmeldeseite der Site, abgefragt auf dem Labor-System selbst (Port 80, sonst HTTPS)."""
        path = f"/{t['site']}/check_mk/login.py"
        cmd = ("code=$( (exec 3<>/dev/tcp/127.0.0.1/80 && "
               f"printf 'GET {path} HTTP/1.0\\r\\nHost: localhost\\r\\n\\r\\n' >&3 && head -1 <&3) 2>/dev/null "
               "| awk '{print $2}'); "
               "if [ -z \"$code\" ] && command -v curl >/dev/null 2>&1; then "
               f"code=$(curl -sk -o /dev/null -w '%{{http_code}}' https://127.0.0.1{path}); fi; "
               "echo \"${code:-000}\"")
        rc, out = self.remote.out(t, cmd, timeout=60)
        return (out.split() or ["000"])[-1].strip()

    # ============================================================ Ergebnis
    def _finish(self, stream, key, title, rows, down, notify):
        if down:
            rows = rows + [{"name": n, "ok": None, "msg": "nicht erreichbar"} for n in down]
        oks = [r["ok"] for r in rows]
        summary = " | ".join(f"{r['name']}: {r['msg']}" for r in rows)
        if False in oks:
            verdict = False
        elif True in oks:
            verdict = True
        else:
            verdict = None
        e = (data()["checkmk"].get(key) if stream == "checkmk" else data()["os"].get(stream, {}).get(key)) or {}
        if verdict is None:
            self._abort(stream, key, e, title, summary, notify)
            self.done.append((title, None))
            return None
        self.rel.set_test(stream, key, verdict, by="labortest", comment=summary, log_path=self.log.path,
                          systems=rows)
        self.done.append((title, verdict))
        if notify:
            self._notify(stream, key, title, verdict, rows)
        return verdict

    def _abort(self, stream, key, e, title, reason, notify):
        last = (e.get("abort") or {}).get("reason")
        self.rel.set_test(stream, key, False, aborted=True, by="labortest", comment=reason)
        if notify and last != reason:
            self._send(f"Labortest nicht möglich: {title}", "warn",
                       [reason, "Der Stand bleibt in Repo 1; der Labortest wird beim nächsten Repo-Sync "
                                "erneut versucht (oder Menü f → 2)."])

    def _notify(self, stream, key, title, ok, rows):
        if not self.cfg["notify"].get("test_results", True):
            return
        e = (data()["checkmk"].get(key) if stream == "checkmk" else data()["os"].get(stream, {}).get(key)) or {}
        has_lab = self.rel.lab_checkmk_possible() if stream == "checkmk" else self.rel.has_lab(stream)
        lines = [f"{'✅' if r['ok'] is True else '❌' if r['ok'] is False else '➖'} **{r['name']}**: {r['msg']}"
                 for r in rows]
        if ok:
            labs = ", ".join(r["name"] for r in rows if r["ok"] is True)
            lines.append(f"Bleibt im Labor installiert ({labs}) – du kannst jetzt selbst prüfen "
                         "(Labor-Site im Browser oder per SSH).")
        lines.append("Nächster Schritt: " + next_step(self.cfg, stream, e, has_lab))
        if self.log.path:
            lines.append(f"Log: {self.log.path}")
        self._send(f"Labor: technische Prüfung {'bestanden' if ok else 'FEHLGESCHLAGEN'} – {title}",
                   "ok" if ok else "error", lines)

    def _send(self, title, level, lines):
        from .notify import Notifier
        try:
            nt = Notifier(self.cfg, self.log, self.dry)
            if nt.enabled:
                sent, err = nt.send(title, level, lines)
                if not sent:
                    self.log.warn(f"Teams-Benachrichtigung fehlgeschlagen: {err}")
        except Exception as ex:
            self.log.warn(f"Teams-Benachrichtigung fehlgeschlagen: {ex}")

    # ============================================================ automatisch / alles Offene
    def candidates(self):
        """Was ein Labortest jetzt prüfen würde: [('os', pid, stand)] und [('checkmk', edition, version)]."""
        res = []
        d = data()
        if self.lt.get("os", True):
            for pid, lst in sorted(d["os"].items()):
                p = self.repo.profile(pid)
                if not p or not self.rel.has_lab(pid):
                    continue
                cur = self.repo.current_snapshot(p, TEST)
                e = lst.get(cur)
                if e and e.get("status") == "neu" and not e.get("test"):
                    res.append(("os", pid, cur))
        if self.lt.get("checkmk", True) and self.rel.lab_checkmk_possible():
            ed = self.cfg["checkmk"]["edition"]
            inv = load_state().get("inventory", {})
            lab_v = [vbase((inv.get(t["name"]) or {}).get("checkmk") or "") for t in self.upd.labs() if t.get("site")]
            lab_v = [v for v in lab_v if v]
            newest = {}
            for e in d["checkmk"].values():
                if e["edition"] != ed or e.get("status") != "neu" or e.get("test") or not e.get("in_test", True):
                    continue
                if e.get("major") and not self.lt.get("major", True):
                    continue
                # Was im Labor installiert ist, bleibt: automatisch nur testen, was neuer ist (älteres von Hand)
                if lab_v and all(vparse(v) >= vparse(e["version"]) for v in lab_v):
                    continue
                b = _branch(e["version"])
                if b and (b not in newest or vparse(e["version"]) > vparse(newest[b])):
                    newest[b] = e["version"]
            res += [("checkmk", ed, v) for v in sorted(newest.values(), key=vparse)]
        return res

    def run_open(self, notify=True):
        """Alle offenen Stände testen (OS zuerst – wie im Wartungsfenster). Liefert False bei einem
        fehlgeschlagenen Test, sonst True."""
        self.recover_stale()
        todo = self.candidates()
        if not todo:
            self.log.info("Labortest: nichts Neues zu testen")
            return True
        ok = True
        for kind, a, b in todo:
            r = self.os(a, b, notify=notify) if kind == "os" else self.checkmk(b, a, notify=notify)
            ok = ok and r is not False
        self.upd.summary("Labortest", {t: (st, STATUS["test_ok"] if st else STATUS["test_fehler"] if st is False
                                           else "nicht getestet") for t, st in self.done})
        return ok

    def auto(self):
        """Nach dem Repo-Sync (Einstellung labtest.auto)."""
        if not self.lt.get("auto", True):
            return True
        if not self.upd.labs():
            return True
        return self.run_open()


def overview(cfg):
    """Labor-Systeme mit letztem Stand (für Menü und Weboberfläche)."""
    st = load_state()
    inv, hosts, snaps = st.get("inventory", {}), st.get("hosts", {}), st.get("repo_snapshots", {})
    res = []
    for t in cfg.get("lab_systems", []):
        i = inv.get(t["name"]) or {}
        c = snaps.get(i.get("profile")) or {}
        res.append({"name": t["name"], "host": t["host"], "site": t.get("site", ""),
                    "enabled": t.get("enabled", True), "label": i.get("label", ""), "profile": i.get("profile", ""),
                    "checkmk": vbase(i.get("checkmk") or ""), "last": hosts.get(t["name"], {}),
                    "os_snapshots": list(reversed(c.get("snapshots") or []))[:15], "os_prod": c.get("current"),
                    "family": (cfg["os_profiles"].get(i.get("profile")) or {}).get("family", "")})
    return res


def last_tests(limit=10, cfg=None):
    """Letzte Labortests (neueste zuerst) aus den Freigabe-Daten."""
    d = data()
    rows = []
    for e in d["checkmk"].values():
        if e.get("test"):
            rows.append({"what": f"Checkmk {e['version']}", **e["test"]})
    from .release import fmt_snapshot
    for pid, lst in d["os"].items():
        label = (cfg["os_profiles"].get(pid) or {}).get("label", pid) if cfg else pid
        for s, e in lst.items():
            if e.get("test"):
                rows.append({"what": f"{label} · Stand {fmt_snapshot(s)}", **e["test"]})
    rows.sort(key=lambda r: r.get("time", ""), reverse=True)
    return rows[:limit]

