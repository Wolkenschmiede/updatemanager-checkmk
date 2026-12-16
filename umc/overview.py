"""Was wartet auf dich, was passiert als Nächstes, was liegt in Repo 1 und Repo 2.

Gemeinsam für Menü, Befehle und Weboberfläche. Liest nur gespeicherten Zustand und Dateien – keine
SSH-Verbindung; aptly wird nur in repo_listing gefragt (aktueller Stand je Repo)."""
import datetime as _dt

from .common import WEEKDAYS, load_state, parse_weekdays, tznow, vbase, vparse
from .release import (OPEN, STATUS, MODE_TEXT, age_days, data, fmt_snapshot, lab_checkmk, lab_for,
                      summary_text)

DAY = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]


def _when(iso):
    try:
        t = _dt.datetime.fromisoformat(iso)
        return f"{t:%d.%m.}"
    except (TypeError, ValueError):
        return "?"


def next_window(cfg):
    """(beginn, ende, läuft_gerade) des nächsten Wartungsfensters oder (None, None, False)."""
    s = cfg["schedule"]
    try:
        days = parse_weekdays(s["weekdays"])
        at = tznow(s.get("timezone", "Europe/Berlin"))
        sh, sm = map(int, s["start"].split(":"))
        eh, em = map(int, s["end"].split(":"))
    except (ValueError, KeyError):
        return None, None, False
    for add in range(0, 8):
        d = at + _dt.timedelta(days=add)
        start = d.replace(hour=sh, minute=sm, second=0, microsecond=0)
        end = d.replace(hour=eh, minute=em, second=0, microsecond=0)
        if WEEKDAYS[d.weekday()] in days and end > at:
            return start, end, start <= at <= end
    return None, None, False


def next_run_text(cfg):
    """z. B. 'Mo 21.12. 09:00–12:00 · 3 Systeme mit OS-Updates · Checkmk-Update für 2 Sites'."""
    start, end, inside = next_window(cfg)
    if not start:
        return "kein Wartungsfenster eingestellt"
    txt = ("läuft gerade bis " + f"{end:%H:%M}") if inside else \
        f"{DAY[start.weekday()]} {start:%d.%m. %H:%M}–{end:%H:%M}"
    st = load_state()
    names = {c["name"] for c in cfg["customers"] if c.get("enabled", True)}
    if cfg["master"].get("host") and cfg["schedule"].get("include_master_os", True):
        names.add(cfg["master"].get("name"))
    inv = st.get("inventory", {})
    os_n = sum(1 for n in names if (inv.get(n) or {}).get("pending"))
    plan = st.get("checkmk_plan") or {}
    cmk_n = len(plan.get("patches") or {}) + len(plan.get("catchup") or {})
    parts = [txt]
    if cfg["schedule"].get("os_update", True):
        parts.append(f"{os_n} System(e) mit OS-Updates" if os_n else "keine offenen OS-Updates")
    if cfg["schedule"].get("checkmk_update", True) and cmk_n:
        parts.append(f"Checkmk-Update für {cmk_n} Site(s)")
    if cfg.get("os_upgrade", {}).get("enabled", True):
        from .osupgrade import pending_count
        n = pending_count(cfg)
        if n:
            parts.append(f"OS-Upgrade für {n} System(e)")
    return " · ".join(parts)


def _stream_state(cfg, stream, e, has_lab):
    from .labtest import effective_mode
    return effective_mode(cfg, stream, e, has_lab)


def resolved_by_check(failure, check):
    """Ein Lauf, der nur an der Vorprüfung gescheitert ist (z. B. Uhrzeit, SSH), gilt als erledigt, sobald eine
    spätere Vorprüfung dieses Systems erfolgreich war. Echte Update-Fehler bleiben bis zum nächsten erfolgreichen
    Lauf derselben Art stehen."""
    if not check or not check.get("ok"):
        return False
    if not str(failure.get("msg") or "").startswith("Vorprüfung"):
        return False
    return str(check.get("time") or "") > str(failure.get("time") or "")


def todo(cfg):
    """'Wartet auf dich': [{'level': bad|warn|info, 'text', 'hint', 'cli', 'web'}], wichtigstes zuerst."""
    items = []

    def add(level, text, hint="", cli="", web=""):
        items.append({"level": level, "text": text, "hint": hint, "cli": cli, "web": web})
    try:
        from . import onboarding
        n = len(onboarding.open_items(cfg))
        if n:
            add("warn", f"Einrichtung abschließen – {n} Schritt(e) offen", "Checkliste mit allen offenen Punkten",
                "e", "#/")
    except Exception:
        pass
    d = data()
    ed = cfg["checkmk"]["edition"]
    has_cmk_lab = lab_checkmk(cfg)
    for e in sorted(d["checkmk"].values(), key=lambda x: vparse(x["version"]) or (0,)):
        if e.get("edition") != ed or e.get("status") not in OPEN or e.get("in_test") is False:
            continue
        mode = _stream_state(cfg, "checkmk", e, has_cmk_lab)
        name = f"Checkmk {e['version']}" + (" (Major)" if e.get("major") else "")
        _todo_entry(add, name, e, mode, has_cmk_lab)
    from .osupgrade import hidden_target, entries as upgrades, text as upgrade_text
    for pid, lst in sorted(d["os"].items()):
        p = cfg["os_profiles"].get(pid)
        if not p or not lst or hidden_target(cfg, pid):
            continue
        newest = max(lst)
        e = lst[newest]
        if e.get("status") not in OPEN or e.get("in_test") is False:
            continue
        has = lab_for(cfg, pid)
        name = f"{p.get('label', pid)} – Stand {fmt_snapshot(newest)}"
        _todo_entry(add, name, e, _stream_state(cfg, pid, e, has), has)
    st = load_state()
    recent = [f for f in st.get("signature_failures", []) if age_days(f.get("time")) < 7]
    if recent:
        add("bad", f"{len(recent)} Datei(en) ohne gültige Herstellersignatur abgelehnt (7 Tage)",
            f"zuletzt {recent[-1].get('file')}: {recent[-1].get('reason')}", "6", "#/runs")
    rs = st.get("repo_sync_result") or {}
    if rs and rs.get("ok") is False:
        add("bad", f"Letzter Repo-Sync am {_when(rs.get('time'))} fehlgeschlagen", "Log ansehen", "6", "#/runs")
    lm = st.get("last_maintenance") or {}
    if lm and lm.get("ok") is False:
        add("bad", f"Letzter Wartungslauf am {_when(lm.get('time'))} mit Fehlern", "Log ansehen", "6", "#/runs")
    pre = st.get("preflight", {})
    for h, rec in sorted(st.get("hosts", {}).items()):
        bad = [k for k, x in rec.items() if isinstance(x, dict) and x.get("ok") is False
               and not resolved_by_check(x, pre.get(h))]
        if bad and h in {c["name"] for c in cfg["customers"]} | {cfg["master"].get("name")}:
            add("bad", f"{h}: letzter Lauf mit Fehler", (rec[bad[0]].get("msg") or "")[:120], "2",
                f"#/systems/{h}")
    for e in sorted(upgrades().values(), key=lambda x: x.get("key", "")):
        name = f"OS-Upgrade {e.get('from_label')} → {e.get('to_label')}"
        s_ = e.get("status")
        if s_ == "test_ok":
            add("warn", f"{name} prüfen und freigeben", upgrade_text(cfg, e), "f → u", "#/releases/osupgrade")
        elif s_ == "test_fehler":
            add("bad", f"{name}: technische Prüfung im Labor fehlgeschlagen", upgrade_text(cfg, e)[:160],
                "f → u", "#/releases/osupgrade")
        elif s_ == "im_test":
            add("info", f"{name}: Labortest läuft", "", "f → u", "#/releases/osupgrade")
        elif s_ == "neu":
            add("info", f"{name}: {upgrade_text(cfg, e)}", "", "f → u", "#/releases/osupgrade")
        bad = [n for n, x in (e.get("systems") or {}).items() if x.get("status") == "fehler"]
        if bad:
            add("bad", f"{name} fehlgeschlagen: {', '.join(bad)}",
                ((e["systems"][bad[0]].get("msg") or "")[:160]), "f → u", "#/releases/osupgrade")
    om = (st.get("os_majors") or {}).get("systems") or {}
    covered = {n for e in upgrades().values() if e.get("status") != "nicht_moeglich"
               for n, i in st.get("inventory", {}).items() if i.get("profile") == e.get("from")}
    om = {n: f for n, f in om.items() if n not in covered}
    if om:
        add("info", f"Neue OS-Major-Version für {len(om)} System(e)",
            ", ".join(f"{n}: {f['current']} -> {f['latest']}" for n, f in sorted(om.items())) +
            " (kein automatisches Upgrade)", "1", "#/")
    order = {"bad": 0, "warn": 1, "info": 2}
    return sorted(items, key=lambda x: order[x["level"]])


def _todo_entry(add, name, e, mode, has_lab):
    st = e.get("status")
    if st == "test_fehler":
        add("bad", f"{name}: technische Prüfung im Labor fehlgeschlagen", "Ursache im Log prüfen, dann erneut testen oder bewusst "
            "ohne Test freigeben", "f", "#/releases")
    elif st == "im_test":
        add("info", f"{name}: Labortest läuft", "", "f", "#/releases")
    elif mode == "manuell" and st == "test_ok":
        add("warn", f"{name} prüfen und freigeben", "technische Prüfung im Labor bestanden – im Labor installiert, "
            "bereit für deine Prüfung und Freigabe", "f", "#/releases")
    elif mode == "manuell":
        add("warn", f"{name} prüfen und freigeben",
            "neu in Repo 1" + ("" if has_lab else " – kein Labor-System für einen automatischen Test"),
            "f", "#/releases")
    elif mode == "nach_test" and st == "neu":
        add("info", f"{name}: wartet auf den Labortest", "läuft automatisch nach dem Repo-Sync", "f", "#/releases")


# ================================================================ Repo 1 und Repo 2
def repo_listing(cfg, repo, current=None):
    """Inhalt beider Repos zum Anzeigen:
    {'repo1': [eintrag], 'repo2': [eintrag]} mit eintrag = {kind, name, version|snapshot, status, text, when,
    note, both}. 'both' markiert, was (unerwartet) in beiden Repos liegt."""
    from .keys import PROD, TEST
    from .labtest import next_step
    from .repo import DEB_RE, RPM_RE
    d = data()
    inv = load_state().get("inventory", {})
    ed = cfg["checkmk"]["edition"]
    pub = {TEST: set(), PROD: set()}
    for p in cfg["os_profiles"].values():
        for kind in (TEST, PROD):
            for f in repo.published_checkmk_files(p, kind):
                m = (DEB_RE if p["family"] == "apt" else RPM_RE).match(f.name)
                if m:
                    pub[kind].add((m[1], m[2]))
    r1, r2 = [], []
    has_cmk_lab = lab_checkmk(cfg)
    labs = {t["name"] for t in cfg.get("lab_systems", [])}
    for e in sorted(d["checkmk"].values(), key=lambda x: (x["edition"] != ed, [-v for v in vparse(x["version"]) or (0,)])):
        k = (e["edition"], e["version"])
        in1, in2 = k in pub[TEST], k in pub[PROD]
        if not (in1 or in2):
            continue
        name = f"Checkmk {e['version']}" + ("" if e["edition"] == ed else f" ({e['edition']})")
        users = sorted(n for n, i in inv.items() if vbase(i.get("checkmk") or "") == e["version"]
                       and i.get("edition") == e["edition"])
        base = {"kind": "checkmk", "name": name, "version": e["version"], "edition": e["edition"],
                "major": bool(e.get("major")), "status": e.get("status"), "both": in1 and in2}
        if in1:
            in_lab = [u for u in users if u in labs]
            r1.append(dict(base, text=_status_sentence(e) + (f" · im Labor installiert ({', '.join(in_lab)})"
                                                             if in_lab else ""),
                           note=next_step(cfg, "checkmk", e, has_cmk_lab) if e.get("status") in OPEN else
                           ("nur für Rollbacks im Labor – kein Release-Kandidat; bleibt mindestens 7 Tage, solange "
                            "installiert immer" if e.get("status") == "bereitgestellt" else "")))
        if in2:
            rel = e.get("release") or {}
            r2.append(dict(base, text=_released_text(rel),
                           note=("installiert: " + ", ".join(users)) if users else "auf keinem System installiert"))
    for pid, p in cfg["os_profiles"].items():
        lst = d["os"].get(pid, {})
        if current is None:
            current = snapshots_now(cfg, repo)
        cur1, cur2 = (current.get(pid) or {}).get("test"), (current.get(pid) or {}).get("freigabe")
        label = p.get("label", pid)
        if cur1:
            e = lst.get(cur1) or {"status": "neu", "snapshot": cur1}
            if p.get("upgrade_from") and not p.get("upgrade_released"):
                src = (cfg["os_profiles"].get(p["upgrade_from"]) or {}).get("label", p["upgrade_from"])
                r1.append({"kind": "os", "name": label, "profile": pid, "snapshot": cur1, "status": "upgrade",
                           "both": False, "text": f"Stand {fmt_snapshot(cur1)} · Ziel des OS-Upgrades von {src}",
                           "note": "wird mit dem Labortest des OS-Upgrades geprüft und mit dessen Freigabe nach "
                                   "Repo 2 übernommen (Freigaben → OS-Upgrades, Menü f → u)"})
                continue
            r1.append({"kind": "os", "name": label, "profile": pid, "snapshot": cur1, "status": e.get("status"),
                       "both": cur1 == cur2, "text": f"Stand {fmt_snapshot(cur1)} · {_status_sentence(e)}",
                       "note": ". ".join(x for x in (summary_text(e),
                                                     next_step(cfg, pid, e, lab_for(cfg, pid))
                                                     if e.get("status") in OPEN else "") if x)})
        if cur2:
            e = lst.get(cur2) or {}
            rel = e.get("release") or {}
            users = sorted(n for n, i in inv.items() if i.get("profile") == pid)
            r2.append({"kind": "os", "name": label, "profile": pid, "snapshot": cur2, "status": e.get("status"),
                       "both": cur1 == cur2, "text": f"Stand {fmt_snapshot(cur2)} · " + _released_text(rel),
                       "note": f"für {len(users)} System(e)"})
    return {"repo1": r1, "repo2": r2}


def snapshots_now(cfg, repo, busy=False):
    """{profil: {'test': stand, 'freigabe': stand}} – live aus aptly bzw. dem rpm-Verzeichnis.
    Ist aptly gerade belegt (Repo-Sync läuft) oder läuft ein Auftrag, gilt der zuletzt gemerkte Stand."""
    from .keys import PROD, TEST
    cached = load_state().get("repo_snapshots") or {}
    res = {}
    for pid, p in cfg["os_profiles"].items():
        c = cached.get(pid) or {}
        cur = {"test": c.get("test_current"), "freigabe": c.get("current")}
        if not busy:
            for k, kind in (("test", TEST), ("freigabe", PROD)):
                try:
                    live = repo.published_snapshot(p, kind)
                except Exception:
                    live = None
                if live is not None:            # '' = leer – nur bei "nicht lesbar" gilt der gemerkte Stand
                    cur[k] = live or None
        res[pid] = cur
    return res


def _released_text(rel):
    """„freigegeben 27.11. von aaron · von Hand“ – ohne doppelte Angaben."""
    by, mode = rel.get("by"), rel.get("mode")
    return (f"freigegeben {_when(rel.get('time'))}"
            + (f" von {by}" if by and by != "automatisch" else "")
            + (f" · {MODE_TEXT.get(mode, mode)}" if mode else ""))


def _status_sentence(e):
    st = e.get("status")
    t = e.get("test") or {}
    if st == "test_ok":
        return (f"technische Prüfung bestanden {_when(t.get('time'))}" if t.get("by") == "labortest"
                else f"Test bestanden {_when(t.get('time'))}")
    if st == "test_fehler":
        return (f"technische Prüfung FEHLGESCHLAGEN {_when(t.get('time'))}" if t.get("by") == "labortest"
                else f"Test FEHLGESCHLAGEN {_when(t.get('time'))}")
    if st == "im_test":
        return "Labortest läuft"
    if st == "neu":
        return f"neu seit {_when(e.get('found'))}" + (" – noch nicht getestet" if not t else "")
    return STATUS.get(st, st or "?")


__all__ = ["todo", "next_window", "next_run_text", "repo_listing"]
