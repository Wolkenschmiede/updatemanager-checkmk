"""Benachrichtigungen: Microsoft Teams (Webhook) und Checkmk (Local Check auf dem Update-Server)."""
import datetime
import json
import socket
import urllib.error
import urllib.request

from .common import expand, load_state, now, update_state, vbase, vparse, window_info

TITLES = {
    "maintenance": "Wartungslauf", "update-os": "OS-Update", "update-checkmk": "Checkmk-Update",
    "repo-sync": "Repo-Aktualisierung", "edition": "Editionswechsel", "test": "Testnachricht",
    "os-upgrade": "OS-Upgrade",
}
LOCAL_CHECK_PATH = "/usr/lib/check_mk_agent/local/updatemanager_checkmk"
LOCAL_CHECK_SCRIPT = "#!/bin/sh\n# updatemanager-checkmk: Status als Checkmk-Services\nexec /usr/local/bin/updatemanager-checkmk checkmk-localcheck\n"


# ================================================================ Teams
class Notifier:
    def __init__(self, cfg, log, dry_run=False):
        self.cfg, self.log, self.dry = cfg, log, dry_run
        self.n = cfg["notify"]

    def _url(self):
        try:
            return open(expand(self.n["teams_webhook_file"])).read().strip() or None
        except OSError:
            return None

    @property
    def enabled(self):
        return bool(self.n.get("teams", False) and self._url())

    def _card(self, title, level, lines, facts):
        color = {"ok": "Good", "warn": "Warning", "error": "Attention"}.get(level, "Default")
        icon = {"ok": "✅", "warn": "⚠️", "error": "❌"}.get(level, "ℹ️")
        body = [{"type": "TextBlock", "text": f"{icon} {title}", "weight": "Bolder", "size": "Medium",
                 "color": color, "wrap": True}]
        if facts:
            body.append({"type": "FactSet", "facts": [{"title": k, "value": v} for k, v in facts]})
        for line in lines[:40]:
            body.append({"type": "TextBlock", "text": line, "wrap": True, "spacing": "None"})
        body.append({"type": "TextBlock", "isSubtle": True, "size": "Small", "wrap": True,
                     "text": f"updatemanager-checkmk auf {socket.gethostname()} · {now():%d.%m.%Y %H:%M}"})
        return {"type": "message", "attachments": [{
            "contentType": "application/vnd.microsoft.card.adaptive", "contentUrl": None,
            "content": {"$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                        "type": "AdaptiveCard", "version": "1.4", "body": body}}]}

    def send(self, title, level="ok", lines=(), facts=()):
        url = self._url()
        if not url:
            return False, "Kein Teams-Webhook hinterlegt"
        if self.dry:
            self.log.info(f"[DRY-RUN] Teams: {title}")
            return True, None
        data = json.dumps(self._card(title, level, list(lines), list(facts))).encode()
        req = urllib.request.Request(url, data=data, method="POST", headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                if r.status >= 300:
                    return False, f"HTTP {r.status}"
        except urllib.error.HTTPError as e:
            return False, f"HTTP {e.code}: {e.read()[:200].decode(errors='replace')}"
        except (urllib.error.URLError, OSError) as e:
            return False, str(getattr(e, "reason", e))
        return True, None

    def report(self, kind, ok, reports, extra=(), manual=False):
        """Ergebnis eines Laufs melden (je nach Einstellung immer oder nur bei Problemen)."""
        if not self.enabled or (manual and not self.n.get("manual_runs", False)):
            return
        n_ok = sum(1 for _, res in reports for r in res.values() if r[0] is True)
        n_err = sum(1 for _, res in reports for r in res.values() if r[0] is False)
        n_skip = sum(1 for _, res in reports for r in res.values() if r[0] is None)
        if ok and not extra and n_ok + n_err + n_skip == 0:
            return
        problems = (not ok) or n_err > 0 or bool(extra)
        if self.n.get("mode", "always") == "problems" and not problems:
            return
        level = "error" if (not ok or n_err) else ("warn" if (n_skip or extra) else "ok")
        lines = []
        for title, res in reports:
            if not res:
                continue
            lines.append(f"**{title}**")
            for name, (st, msg) in res.items():
                sym = "✅" if st is True else "❌" if st is False else "➖"
                lines.append(f"{sym} {name}: {msg}")
        lines += [f"⚠️ {x}" for x in extra]
        facts = [("Ergebnis", "erfolgreich" if level == "ok" else "mit Hinweisen" if level == "warn" else "FEHLER")]
        if n_ok + n_err + n_skip:
            facts.append(("Systeme", f"{n_ok} OK, {n_err} Fehler, {n_skip} übersprungen"))
        title = f"{TITLES.get(kind, kind)}: " + ("erfolgreich" if level == "ok" else "mit Hinweisen" if level == "warn"
                                               else "Fehler")
        sent, err = self.send(title, level, lines, facts)
        if not sent:
            self.log.warn(f"Teams-Benachrichtigung fehlgeschlagen: {err}")


def signature_alarm(cfg, log, failures, dry_run=False):
    """Pakete ohne gültige Herstellersignatur: im Zustand festhalten und sofort melden.

    Gilt immer – unabhängig von 'nur bei Problemen' und auch für manuell gestartete Läufe.
    """
    if not failures:
        return
    if not dry_run:
        def _save(s):
            lst = s.setdefault("signature_failures", [])
            lst.extend(failures)
            del lst[:-50]
        update_state(_save)
    nt = Notifier(cfg, log, dry_run)
    if not nt.enabled:
        return
    lines = [f"❌ **{f['file']}** – {f['what']}: {f['reason']}" for f in failures[:20]]
    if len(failures) > 20:
        lines.append(f"… und {len(failures) - 20} weitere (siehe Log)")
    lines.append("Die Dateien wurden **nicht** ins Repo übernommen bzw. aus dem Repo genommen und liegen zur "
                 "Untersuchung unter quarantaene/abgelehnt. Ursache prüfen: beschädigter Download, "
                 "geänderter Herstellerschlüssel oder Manipulation.")
    if log.path:
        lines.append(f"Log: {log.path}")
    sent, err = nt.send("Signaturprüfung fehlgeschlagen – Paket verworfen", "error", lines,
                        [("Betroffen", f"{len(failures)} Datei(en)")])
    if not sent:
        log.warn(f"Teams-Benachrichtigung fehlgeschlagen: {err}")


# ================================================================ Test-Repo: neue Staende, Erinnerungen
def _production(cfg):
    """Namen der Produktivsysteme (aktive Kunden und Master)."""
    names = [c["name"] for c in cfg["customers"] if c.get("enabled", True)]
    if cfg["master"].get("host"):
        names.append(cfg["master"]["name"])
    return names


def cmk_audience(cfg, entry, inv=None):
    """(bekommt es, fehlt für) – welche Sites eine neue Checkmk-Version betrifft."""
    inv = inv if inv is not None else load_state().get("inventory", {})
    systems = [c for c in cfg["customers"] if c.get("enabled", True) and c.get("site")]
    if cfg["master"].get("host") and cfg["master"].get("site"):
        systems.append(cfg["master"])
    ver, ed = entry["version"], entry["edition"]
    gets, missing = [], []
    for t in systems:
        i = inv.get(t["name"]) or {}
        sv = vbase(i.get("checkmk") or "")
        if not sv or i.get("edition") != ed or vparse(sv) >= vparse(ver):
            continue
        if i.get("profile") not in (entry.get("files") or {}):
            missing.append(f"{t['name']} ({i.get('label') or '?'})")
            continue
        if vparse(sv)[:3] == vparse(ver)[:3] or entry.get("major"):
            gets.append(t["name"])
    return gets, missing


def announce_new(cfg, log, repo, dry_run=False):
    """Neue Checkmk-Versionen und OS-Stände in Repo 1 sofort melden (notify.new_versions)."""
    if not (repo.new_checkmk or repo.new_os) or not cfg["notify"].get("new_versions", True):
        return False
    nt = Notifier(cfg, log, dry_run)
    if not nt.enabled:
        return False
    from .labtest import next_step
    from .release import Releases, data, fmt_snapshot, summary_text
    d, inv, rel = data(), load_state().get("inventory", {}), Releases(repo)
    lt = cfg.get("labtest", {})
    prod = set(_production(cfg))
    lines, major, cmk = [], False, False
    for ed, ver in sorted(set(repo.new_checkmk), key=lambda x: vparse(x[1]) or (0,)):
        e = d["checkmk"].get(f"{ed}:{ver}")
        if not e:
            continue
        cmk = True
        gets, missing = cmk_audience(cfg, e, inv)
        major = major or bool(e.get("major"))
        lines.append(f"🆕 **Checkmk {ver}** ({ed}, {'**neue Major-Version**' if e.get('major') else 'Patch'}) – "
                     f"betrifft: {', '.join(gets) or 'kein System'}")
        if missing:
            lines.append(f"    nicht verfügbar für: {', '.join(missing)} – dort ist zuerst ein OS-Upgrade nötig")
        auto = lt.get("auto", True) and lt.get("checkmk", True) and rel.lab_checkmk_possible() and \
            (lt.get("major", True) or not e.get("major"))
        lines.append("    " + ("Labortest startet automatisch. " if auto else "")
                     + next_step(cfg, "checkmk", e, rel.lab_checkmk_possible()))
    if cmk:
        lines.append("Änderungen (Werks): https://checkmk.com/werks")
    from .osupgrade import hidden_target
    for pid, snap in repo.new_os:
        p = repo.profile(pid) or {}
        e = d["os"].get(pid, {}).get(snap)
        if not e:
            continue
        if hidden_target(cfg, pid):         # Ziel eines OS-Upgrades: eigene Meldung beim Labortest
            lines.append(f"🆕 **{p.get('label', pid)}** (Ziel eines OS-Upgrades) – Stand {fmt_snapshot(snap)} "
                         "in Repo 1, Labortest des Upgrades folgt")
            continue
        users = sorted(n for n, i in inv.items() if i.get("profile") == pid and n in prod)
        lines.append(f"🆕 **{p.get('label', pid)}** – Stand {fmt_snapshot(snap)}: "
                     f"{summary_text(e) or 'erster Stand'} – betrifft {len(users)} System(e)"
                     + (f" ({', '.join(users[:8])}{' …' if len(users) > 8 else ''})" if users else ""))
        pk = (e.get("summary") or {}).get("packages") or []
        if pk:
            lines.append("    " + ", ".join(pk[:6]) + (" …" if len(pk) > 6 else ""))
        auto = lt.get("auto", True) and lt.get("os", True) and rel.has_lab(pid)
        lines.append("    " + ("Labortest startet automatisch. " if auto else "")
                     + next_step(cfg, pid, e, rel.has_lab(pid)))
    if not lines:
        return False
    sent, err = nt.send("Neu in Repo 1", "warn" if major else "ok", lines)
    if not sent:
        log.warn(f"Teams-Benachrichtigung fehlgeschlagen: {err}")
    return sent


def remind_waiting(cfg, log, repo, dry_run=False):
    """Erinnerung, wenn eine Freigabe länger als notify.remind_days auf eine Handlung wartet
    (Test fehlgeschlagen, manuelle Freigabe offen, Labortest steht aus). Je Stand höchstens alle
    remind_days Tage. Liefert die Liste der Texte."""
    days = int(cfg["notify"].get("remind_days") or 0)
    if days <= 0:
        return []
    from .labtest import effective_mode, next_step
    from .release import STATUS, Releases, _update, age_days, data
    rel, d = Releases(repo), data()
    todo = []
    for k, e in d["checkmk"].items():
        if e["edition"] == cfg["checkmk"]["edition"] and e.get("in_test", True):
            todo.append(("checkmk", k, e, rel.lab_checkmk_possible(), f"Checkmk {e['version']}"))
    from .keys import TEST
    from .osupgrade import hidden_target
    for pid, lst in d["os"].items():
        p = repo.profile(pid)
        if hidden_target(cfg, pid):
            continue
        cur = repo.current_snapshot(p, TEST) if p else None
        if cur in lst:
            todo.append((pid, cur, lst[cur], rel.has_lab(pid), f"{(p or {}).get('label', pid)} – Stand {cur}"))
    items = []
    for stream, key, e, has_lab, label in todo:
        st = e.get("status")
        if st not in ("neu", "test_ok", "test_fehler"):
            continue
        since = (e.get("test") or {}).get("time") if st != "neu" else e.get("found")
        if age_days(since) < days or (e.get("reminded") and age_days(e["reminded"]) < days):
            continue
        mode = effective_mode(cfg, stream, e, has_lab)
        if st != "test_fehler" and (mode == "ungetestet" or (mode == "nach_test" and st == "test_ok")):
            continue                       # wird planmaessig automatisch freigegeben
        items.append((stream, key, f"{label}: {STATUS[st]} seit {int(age_days(since))} Tagen – "
                                   + next_step(cfg, stream, e, has_lab)))
    if not items:
        return []
    nt = Notifier(cfg, log, dry_run)
    sent = False
    if nt.enabled:
        sent, err = nt.send("Freigaben warten", "warn", [f"⏳ {t}" for _, _, t in items])
        if not sent:
            log.warn(f"Teams-Benachrichtigung fehlgeschlagen: {err}")
    for _, _, t in items:
        log.warn(f"Wartet: {t}")
    if sent and not dry_run:
        stamp_ = now().isoformat(timespec="seconds")

        def fn(dd):
            for stream, key, _ in items:
                x = dd["checkmk"].get(key) if stream == "checkmk" else dd["os"].get(stream, {}).get(key)
                if x:
                    x["reminded"] = stamp_
        _update(fn)
    return [t for _, _, t in items]


def os_major_check(cfg, log, dry_run=False):
    """Neue OS-Major-Version für Kunden/Master? Kein Upgrade – nur festhalten und einmal je System melden."""
    from .osprofiles import newer_os_major
    inv = load_state().get("inventory", {})
    found = {}
    for n in _production(cfg):
        i = inv.get(n) or {}
        new = newer_os_major(i.get("os_id"), i.get("os_version"), cfg["notify"].get("os_latest"))
        if new:
            found[n] = {"label": i.get("label") or i.get("os_id"), "os_id": i.get("os_id"),
                        "current": i.get("os_version"), "latest": new}
    if dry_run:
        return found
    old = load_state().get("os_majors_notified", {})
    fresh = [n for n, f in found.items() if old.get(n) != f["latest"]]
    sent = False
    nt = Notifier(cfg, log, dry_run)
    if fresh and cfg["notify"].get("os_major", True) and nt.enabled:
        lines = [f"{'🆕 ' if n in fresh else ''}**{n}**: {f['label']} → {f['os_id']} {f['latest']}"
                 for n, f in sorted(found.items())]
        from .osupgrade import entries as _upg
        prof = {n: (inv.get(n) or {}).get("profile") for n in found}
        ways = {e["from"]: e for e in _upg().values()}
        lines.append("Es wird **nichts automatisch** eingespielt: Der Update-Manager spiegelt das neue Betriebssystem "
                     "und testet das Upgrade auf einem Labor-System mit dem alten OS. Auf Kunden und Master kommt es "
                     "erst nach deiner Freigabe (Menü f → u) – im Wartungsfenster nacheinander, der Master zuletzt.")
        for src, e in sorted(ways.items()):
            if e.get("reason") and src in prof.values():
                lines.append(f"{e['from_label']}: {e['reason']}")
        sent, err = nt.send("Neue OS-Major-Version verfügbar", "warn", lines,
                            [("Systeme", str(len(found)))])
        if not sent:
            log.warn(f"Teams-Benachrichtigung fehlgeschlagen: {err}")
    for n in fresh:
        log.info(f"{n}: neue OS-Major-Version verfügbar ({found[n]['label']} -> {found[n]['latest']})")

    def save(s):
        s["os_majors"] = {"time": now().isoformat(timespec="seconds"), "systems": found}
        if sent or not (cfg["notify"].get("os_major", True) and nt.enabled):
            s["os_majors_notified"] = {n: f["latest"] for n, f in found.items()}
    update_state(save)
    return found


# ================================================================ Checkmk Local Check
def _age_h(iso):
    try:
        return (now() - datetime.datetime.fromisoformat(iso)).total_seconds() / 3600
    except (TypeError, ValueError):
        return None


def _svc(state, name, text, perf="-"):
    return f'{state} "{name}" {perf} {text}'


def localcheck_lines(cfg):
    """Ausgabe für den Checkmk-Agenten (Local Check): Status des Update-Managers als Services."""
    st = load_state()
    out = []
    # --- Repo-Aktualisierung (taeglich)
    rs = st.get("repo_sync_result") or {}
    age = _age_h(rs.get("time"))
    if age is None:
        out.append(_svc(1, "Updatemanager Repo-Sync", "Noch kein Repo-Abgleich gelaufen"))
    else:
        s = 2 if not rs.get("ok") else (2 if age > 96 else 1 if age > 48 else 0)
        txt = ("Letzter Abgleich FEHLGESCHLAGEN" if not rs.get("ok") else "Letzter Abgleich OK") + \
              f" vor {age:.0f} h" + (" – zu lange her" if rs.get("ok") and age > 48 else "")
        out.append(_svc(s, "Updatemanager Repo-Sync", txt, f"age_hours={age:.1f};48;96"))
    # --- Wartungslauf
    lm = st.get("last_maintenance") or {}
    age = _age_h(lm.get("time"))
    try:
        from .common import parse_weekdays
        interval_h = 7 * 24 / max(1, len(parse_weekdays(cfg["schedule"]["weekdays"]))) + 24
    except Exception:
        interval_h = 8 * 24
    if age is None:
        out.append(_svc(1, "Updatemanager Wartungslauf", "Noch kein Wartungslauf"))
    else:
        s = 2 if not lm.get("ok") else (1 if age > interval_h else 0)
        txt = ("Letzter Lauf mit FEHLERN" if not lm.get("ok") else "Letzter Lauf OK") + f" vor {age / 24:.1f} Tagen"
        if lm.get("ok") and age > interval_h:
            txt += " – Zeitplan prüfen"
        out.append(_svc(s, "Updatemanager Wartungslauf", txt, f"age_hours={age:.1f}"))
    # --- Systeme (letztes Ergebnis je Host)
    failed = sorted({h for h, rec in st.get("hosts", {}).items()
                     for k, e in rec.items() if isinstance(e, dict) and e.get("ok") is False})
    if failed:
        out.append(_svc(2, "Updatemanager Systeme", f"{len(failed)} mit Fehler beim letzten Lauf: {', '.join(failed)}",
                        f"failed={len(failed)}"))
    else:
        n = len(cfg.get("customers", [])) + (1 if cfg.get("master", {}).get("host") else 0)
        out.append(_svc(0, "Updatemanager Systeme", f"{n} Systeme, keine Fehler beim letzten Lauf", "failed=0"))
    # --- Checkmk-Versionen
    plan = st.get("checkmk_plan") or {}
    chk = st.get("checkmk_check") or {}
    blocked = plan.get("blocked") or []
    if blocked:
        out.append(_svc(1, "Updatemanager Checkmk-Versionen", f"{len(blocked)} Hinweis(e): {blocked[0]}"
                        + (" (weitere im Status)" if len(blocked) > 1 else "")))
    else:
        majors = chk.get("majors") or []
        txt = "Keine Blockaden" + (f", neue Major-Version im Repo: {', '.join(majors)}" if majors else "")
        out.append(_svc(0, "Updatemanager Checkmk-Versionen", txt))
    # --- Herstellersignaturen (CRIT, solange eine Ablehnung juenger als 7 Tage ist)
    recent = [f for f in st.get("signature_failures", []) if (_age_h(f.get("time")) or 1e9) < 7 * 24]
    if recent:
        last = recent[-1]
        out.append(_svc(2, "Updatemanager Signaturen",
                        f"{len(recent)} Datei(en) ohne gültige Herstellersignatur abgelehnt (7 Tage), zuletzt "
                        f"{last.get('file')}: {last.get('reason')}", f"rejected={len(recent)}"))
    else:
        out.append(_svc(0, "Updatemanager Signaturen", "Keine Ablehnungen in den letzten 7 Tagen", "rejected=0"))
    # --- Freigaben (Test-Repo -> Freigabe-Repo)
    out.append(_releases_service(cfg, st))
    # --- neue OS-Major-Versionen (nur Info)
    om = (st.get("os_majors") or {}).get("systems") or {}
    if om:
        from .osupgrade import pending_count
        pc = pending_count(cfg)
        out.append(_svc(0, "Updatemanager OS-Versionen", f"Neue OS-Major-Version verfügbar für {len(om)} System(e): "
                        + ", ".join(f"{n} ({f['current']} -> {f['latest']})" for n, f in sorted(om.items()))
                        + (f" – OS-Upgrade freigegeben für {pc} System(e), im nächsten Wartungsfenster" if pc
                           else " – Upgrade nur nach Labortest und Freigabe (Menü f → u)"),
                        f"os_major={len(om)}|os_upgrade_pending={pc}"))
    else:
        out.append(_svc(0, "Updatemanager OS-Versionen", "Alle Systeme auf der neuesten OS-Major-Version", "os_major=0"))
    # --- Wartungsfenster (Info)
    try:
        inside, _ = window_info(cfg["schedule"])
        s = cfg["schedule"]
        out.append(_svc(0, "Updatemanager Zeitplan",
                        f"Wartungsfenster {s['weekdays']} {s['start']}-{s['end']}" + (" – läuft gerade" if inside else "")))
    except Exception:
        pass
    return out


def _releases_service(cfg, st):
    """WARN bei fehlgeschlagenem Labortest oder wenn eine Freigabe länger als remind_days wartet."""
    d = st.get("freigaben") or {}
    days = int(cfg["notify"].get("remind_days") or 0) or 7
    entries = [(f"Checkmk {e['version']}", e) for e in (d.get("checkmk") or {}).values()
               if e.get("edition") == cfg["checkmk"]["edition"] and e.get("in_test", True)]
    for pid, lst in (d.get("os") or {}).items():
        if lst:
            newest = max(lst, key=lambda s_: s_)
            entries.append((f"{pid} {newest}", lst[newest]))
    fail = [n for n, e in entries if e.get("status") == "test_fehler"]
    wait = []
    for n, e in entries:
        if e.get("status") in ("neu", "test_ok"):
            since = (e.get("test") or {}).get("time") or e.get("found")
            age = _age_h(since)
            if age is not None and age > days * 24:
                wait.append(f"{n} ({age / 24:.0f} Tage)")
    n_new = sum(1 for _, e in entries if e.get("status") == "neu")
    n_ok = sum(1 for _, e in entries if e.get("status") == "test_ok")
    perf = f"neu={n_new}|test_ok={n_ok}|test_fehler={len(fail)}|wartet={len(wait)}"
    txt = f"Repo 1: {n_new} neu, {n_ok} Test bestanden, {len(fail)} Test fehlgeschlagen"
    if fail:
        return _svc(1, "Updatemanager Freigaben", f"{txt} – Labortest FEHLGESCHLAGEN: {', '.join(fail)}", perf)
    if wait:
        return _svc(1, "Updatemanager Freigaben", f"{txt} – wartet länger als {days} Tage: {', '.join(wait)}", perf)
    return _svc(0, "Updatemanager Freigaben", txt, perf)
