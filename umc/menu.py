"""Interaktives Menü."""
import concurrent.futures as cf
from pathlib import Path
import re

from . import config, setup
from .cmkapi import CheckmkAPI
from .common import (CONF_FILE, LOG_DIR, Log, bold, dim, green, load_state, now, red, run, run_lock, sudo_write, update_state, vbase, vparse,
                     weekdays_de, yellow)
from .remote import Remote
from .keys import PROD, TEST
from .repo import Repo
from .ui import Abort, ask, ask_choice, ask_int, ask_yes, header, menu, page, pause, table
from .updates import Updater


class Ctx:
    """Hält Konfiguration und Testmodus; baut bei Bedarf die Werkzeuge."""

    def __init__(self, cfg, dry=False):
        self._cfg, self.dry = cfg, dry
        self._mtime = self._stamp()

    @staticmethod
    def _stamp():
        try:
            return CONF_FILE.stat().st_mtime_ns
        except OSError:
            return None

    @property
    def cfg(self):
        """Immer der aktuelle Stand – auch wenn die Weboberfläche die Einstellungen geändert hat."""
        m = self._stamp()
        if m is not None and m != self._mtime:
            fresh = config.load()
            if fresh is not None:
                self._cfg = fresh
            self._mtime = m
        return self._cfg

    @cfg.setter
    def cfg(self, value):
        self._cfg = value
        self._mtime = self._stamp()

    def save(self):
        config.save(self._cfg)
        self._mtime = self._stamp()

    def tools(self, kind=None, enforce_window=False):
        log = Log(kind)
        remote = Remote(self.cfg, log, self.dry)
        api = CheckmkAPI(self.cfg["master"], log, self.dry)
        repo = Repo(self.cfg, log, self.dry)
        upd = Updater(self.cfg, log, remote, api, repo, self.dry, enforce_window)
        return log, remote, api, repo, upd


def _ts(entry):
    if not entry:
        return dim("–")
    t = entry.get("time", "")[:16].replace("T", " ")
    ok = entry.get("ok")
    sym = green("OK") if ok is True else red("FEHLER") if ok is False else yellow("–")
    return f"{t} {sym}"


def run_job(ctx, kind, fn):
    """Führt einen Lauf mit Logdatei und Sperre aus. Liefert True bei Erfolg."""
    log, remote, api, repo, upd = ctx.tools(kind)
    ok = False
    try:
        with run_lock():
            ok = fn(log, remote, api, repo, upd)
        if kind in ("maintenance", "update-os", "update-checkmk", "edition") and upd.reports:
            from .notify import Notifier
            Notifier(ctx.cfg, log, ctx.dry).report(kind, ok, upd.reports, upd.blocked, manual=True)
        repo.flush_sig_alerts()
        print()
        print(green("Fertig.") if ok else red("Mit Fehlern beendet."), dim(f"Log: {log.path}") if log.path else "")
    except RuntimeError as e:
        print(red(str(e)))
    finally:
        log.close()
    return bool(ok)


def _run_logged(ctx, kind, fn, confirm=None):
    """Wie run_job, mit optionaler Rückfrage und Pause danach (für das Menü)."""
    if confirm and not ctx.dry and not ask_yes(confirm, False):
        return
    run_job(ctx, kind, fn)
    pause()


# ================================================================ Status
def status_view(ctx, wait=True):
    cfg = ctx.cfg
    log, remote, api, repo, upd = ctx.tools()
    log.echo = False
    header("Status-Übersicht")
    st = load_state()
    hosts = st.get("hosts", {})
    inv_all = st.get("inventory", {})
    targets = []
    if cfg["master"].get("host"):
        targets.append(("Master", config.master_target(cfg)))
    targets += [("Kunde", c) for c in cfg["customers"]]
    targets += [("Labor", dict(t, role="labor")) for t in cfg.get("lab_systems", [])]

    def probe(item):
        role, t = item
        if not t.get("enabled", True):
            return role, t, None, "deaktiviert"
        info = upd.detect(t, pending=True)
        return role, t, info, None if info else "nicht erreichbar"
    print(dim("  Erfasse Systeme (OS, offene Updates, Checkmk) ..."))
    with cf.ThreadPoolExecutor(max_workers=10) as ex:
        res = list(ex.map(probe, targets))
    infos = {t["name"]: info for _, t, info, _ in res if info}
    plan = upd.plan(infos) if cfg["master"].get("host") else {"patches": {}, "major": None, "blocked": []}
    rows = []
    for role, t, info, err in res:
        h = hosts.get(t["name"], {})
        if err:
            rows.append([role, t["name"], dim("–"), red(err) if err != "deaktiviert" else dim(err),
                         "", "", _ts(h.get("os")), _ts(h.get("checkmk"))])
            continue
        pend = info.get("pending")
        pend_s = dim("?") if pend is None else (green("0") if pend == 0 else yellow(str(pend)))
        cmk = vbase(info.get("checkmk")) or dim("keine Site")
        nxt = ""
        if t["name"] in plan["patches"]:
            nxt = yellow(f"-> {plan['patches'][t['name']]}")
        elif t["name"] in plan.get("catchup", {}):
            nxt = yellow(f"-> {plan['catchup'][t['name']]} (Major, nachholen)")
        elif plan.get("major") and t["name"] in plan["major"]["targets"] and \
                plan["major"]["targets"][t["name"]] != vbase(info.get("checkmk")):
            nxt = yellow(f"-> {plan['major']['targets'][t['name']]} (Major)")
        rows.append([role, t["name"], info["label"], green("OK"), pend_s, f"{cmk} {nxt}".strip(),
                     _ts(h.get("os")), _ts(h.get("checkmk"))])
    table(["Rolle", "Name", "Betriebssystem", "SSH", "OS-Upd.", "Checkmk (→ nächster Lauf)",
           "Letztes OS-Update", "Letztes CMK-Update"], rows)
    for b in plan.get("blocked", []):
        print(yellow(f"  ! {b}"))

    print()
    from .release import fmt_snapshot
    for p in repo.profiles():
        cur, tcur = repo.current_snapshot(p, PROD), repo.current_snapshot(p, TEST)
        vers, tvers = repo.repo_versions(p, PROD), repo.repo_versions(p, TEST)
        print(f"  Repo 2 (Freigabe) {p.get('label', p['id']):<22} Stand: "
              f"{fmt_snapshot(cur) if cur else red('noch keiner')}   Checkmk: {', '.join(vers) or dim('keine')}")
        if tcur or tvers:
            print(yellow(f"  Repo 1 (Test)     {p.get('label', p['id']):<22} Stand: {fmt_snapshot(tcur) if tcur else '–'}"
                         f"   Checkmk: {', '.join(tvers) or '–'}   → Menü f"))
    ls = st.get("last_sync")
    if ls:
        print(f"  Letzter Repo-Sync:     {ls['time'][:16].replace('T', ' ')}")
    chk = st.get("checkmk_check") or {}
    for mv in chk.get("majors", []):
        print(yellow(f"  Neue Major-Version beim Hersteller: {mv}"))
    for v, pids in (chk.get("unsupported") or {}).items():
        print(yellow(f"  Checkmk {v} nicht verfügbar für: {', '.join(pids)} (OS-Upgrade nötig)"))
    from .osupgrade import entries as _upg, text as _upg_text
    for n, f in sorted(((st.get("os_majors") or {}).get("systems") or {}).items()):
        e = next((x for x in _upg().values() if x.get("from") == (inv_all.get(n) or {}).get("profile")), None)
        how = f"OS-Upgrade: {_upg_text(ctx.cfg, e)} → Menü f → u" if e else "kein automatisches Upgrade"
        print(yellow(f"  Neue OS-Major-Version für {n}: {f['label']} -> {f['os_id']} {f['latest']} ({how})"))
    s = cfg["schedule"]
    print(f"  Wartungsfenster:       {weekdays_de(s['weekdays'])} {s['start']}-{s['end']} ({s['timezone']})"
          f"   Checkmk-Major automatisch: {'ja' if cfg['checkmk'].get('major_auto') else 'nein'}")
    lm = st.get("last_maintenance")
    if lm:
        print(f"  Letzter Wartungslauf:  {_ts(lm)}")
    for line in setup.next_runs(cfg):
        print(dim(f"  {line}"))
    if wait:
        pause()


# ================================================================ Kunden
def customer_menu(ctx, c):
    while True:
        info = [f"{bold(c['name'])}  {c['host']}  Site: {c['site'] or '–'}  Checkmk-Host: {c['checkmk_host'] or '–'}",
                f"Status: {'aktiv' if c.get('enabled', True) else 'deaktiviert'}" + (f"   Notiz: {c['notes']}" if c.get("notes") else "")]
        k = menu(f"Kunde {c['name']}", [
            ("1", "Bearbeiten"),
            ("2", "Deaktivieren" if c.get("enabled", True) else "Aktivieren"),
            ("3", "Verbindung testen (Vorprüfung)"),
            ("4", "Vorbereiten (Skript erzeugen / automatisch ausführen)"),
            ("5", "System erfassen (OS, Pakete, Checkmk)"),
            ("6", "OS-Update jetzt"),
            ("7", "Checkmk-Update jetzt"),
            ("9", "Löschen"),
        ], info=info)
        if k is None:
            return
        if k == "1":
            before = (c["host"], c.get("ssh_port"), c.get("jumphost"))
            setup.edit_customer(ctx.cfg, c)
            ctx.save()
            if before != (c["host"], c.get("ssh_port"), c.get("jumphost")):
                from . import onboarding
                onboarding.forget(c["name"])
        elif k == "2":
            c["enabled"] = not c.get("enabled", True)
            ctx.save()
        elif k == "3":
            _run_logged(ctx, None, lambda log, r, a, rp, u: u.check_all([c["name"]]))
        elif k == "4":
            prepare_dialog(ctx, c)
        elif k == "5":
            _run_logged(ctx, None, lambda log, r, a, rp, u: u.inventory_all([c["name"]], pending=True))
        elif k == "6":
            _run_logged(ctx, "update-os", lambda log, r, a, rp, u: u.os_update_all([c["name"]], include_master=False),
                        f"OS-Update für {c['name']} jetzt ausführen (ggf. mit Neustart)?")
        elif k == "7":
            _run_logged(ctx, "update-checkmk", lambda log, r, a, rp, u: u.checkmk_update_all([c["name"]], include_master=False),
                        f"Checkmk-Update für {c['name']} jetzt ausführen?")
        elif k == "9":
            if ask_yes(f"Kunde {c['name']} wirklich löschen (nur aus der Konfiguration)?", False):
                ctx.cfg["customers"].remove(c)
                ctx.save()
                from . import onboarding
                onboarding.forget(c["name"])
                print(dim("  Auf der VM bleibt die Vorbereitung bestehen. Rückgängig machen: tools/entfernen-system.sh "
                          "(siehe Hilfe, Kapitel 'Entfernen und komplett zurücksetzen')."))
                pause()
                return


def prepare_dialog(ctx, t):
    log = Log()
    k = menu(f"{t['name']} vorbereiten", [
        ("1", "Skript erzeugen (zum manuellen Kopieren und Ausführen)"),
        ("2", "Automatisch per Admin-Login ausführen (scp + sudo)"),
    ], info=["Richtet auf dem Zielsystem ein: svc-update-User + Schlüssel, sudo-Regeln,",
             "Repo-Schlüssel, Paketquellen über Tunnel, NTP, Abschalten der Auto-Updates.",
             "Details: updatemanager-checkmk --help (Kapitel 'Neuen Kunden einrichten')"])
    if k == "1":
        p = setup.prepare_script(ctx.cfg, t, log)
        if p:
            print(green(f"\nSkript erzeugt: {p}"))
            print("Auf das Zielsystem kopieren und dort ausführen, z. B.:")
            port = t.get("ssh_port") or 22
            print(bold(f"  scp -P {port} {p} <admin>@{t['host']}:/tmp/"))
            print(bold(f"  ssh -t -p {port} <admin>@{t['host']} sudo bash /tmp/{p.name}"))
        pause()
    elif k == "2":
        if setup.push_prepare(ctx.cfg, t, log) and ask_yes("Verbindung jetzt testen?", True):
            _run_logged(ctx, None, lambda lg, r, a, rp, u: u.check_all([t["name"]]))
        else:
            pause()


# ================================================================ Master
def master_menu(ctx):
    while True:
        m = ctx.cfg["master"]
        info = [f"{bold(m.get('name') or '-')}  {m.get('host') or '-'}  Site: {m.get('site') or '-'}",
                f"REST-API: {m.get('api_url') or '-'}  (User {m.get('api_user')})",
                f"Checkmk-Host für Downtime: {m.get('checkmk_host') or '–'}"]
        k = menu("Master", [
            ("1", "Bearbeiten / neu anlegen"),
            ("2", "REST-API testen"),
            ("3", "Verbindung testen (Vorprüfung SSH/sudo/Tunnel)"),
            ("4", "Vorbereiten (Skript erzeugen / automatisch ausführen)"),
            ("5", "System erfassen (OS, Pakete, Checkmk)"),
        ], info=info)
        if k is None:
            return
        if k == "1":
            before = (m.get("host"), m.get("ssh_port"), m.get("jumphost"))
            setup.edit_master(ctx.cfg)
            ctx.save()
            if before != (m.get("host"), m.get("ssh_port"), m.get("jumphost")):
                from . import onboarding
                onboarding.forget(m.get("name"))
            pause()
        elif k == "2":
            setup.test_api(ctx.cfg)
            pause()
        elif k == "3":
            _run_logged(ctx, None, lambda log, r, a, rp, u: u.check_all([m["name"]]))
        elif k == "4":
            prepare_dialog(ctx, config.master_target(ctx.cfg))
        elif k == "5":
            _run_logged(ctx, None, lambda log, r, a, rp, u: u.inventory_all([m["name"]], pending=True))


# ================================================================ Zeitplan
def schedule_menu(ctx):
    while True:
        s, u = ctx.cfg["schedule"], ctx.cfg["updates"]
        info = [f"Wartungsfenster: {bold(weekdays_de(s['weekdays']) + ' ' + s['start'] + '-' + s['end'])} ({s['timezone']})",
                f"Repo-Sync täglich: {s['repo_sync']}",
                f"OS-Updates: {'ja' if s['os_update'] else 'nein'} (Master: {'ja' if s['include_master_os'] else 'nein'}, "
                f"Kunden gleichzeitig: {u['batch_size'] or 'alle'})   Checkmk-Updates: {'ja' if s['checkmk_update'] else 'nein'}",
                f"Downtime pro Host: {u['downtime_min']} min   Kein neuer Host < {s['min_minutes_left']} min vor Ende"]
        info += [dim(x) for x in setup.next_runs(ctx.cfg)]
        k = menu("Wartungsfenster & Zeitplan", [
            ("1", "Bearbeiten"),
            ("2", "Zeitplan aktivieren (einmalig, danach gelten Änderungen sofort)"),
            ("3", "Zeitplan deaktivieren"),
            ("4", "Timer-Status anzeigen"),
        ], info=info)
        if k is None:
            return
        log = Log()
        if k == "1":
            setup.edit_schedule(ctx.cfg)
            ctx.save()
            from .scheduler import mark_past
            mark_past(ctx.cfg)
            st_ = setup.timer_state()
            if st_ == "neu":
                print(green("Gespeichert – gilt sofort."))
            elif st_ == "alt":
                print(yellow("Gespeichert. Einmalig noch Punkt 2 ausführen (Umstellung auf den neuen Zeitplan)."))
            else:
                print(yellow("Gespeichert. Der Zeitplan ist noch nicht aktiv – Punkt 2 ausführen."))
            for line in setup.next_runs(ctx.cfg):
                print(dim(f"  {line}"))
            pause()
        elif k == "2":
            setup.install_timers(ctx.cfg, log)
            pause()
        elif k == "3":
            if ask_yes("Automatische Läufe wirklich abschalten?", False):
                setup.remove_timers(log)
            pause()
        elif k == "4":
            setup.show_timers()
            pause()


# ================================================================ SSH & Tunnel
def ssh_menu(ctx):
    while True:
        s, r = ctx.cfg["ssh"], ctx.cfg["repo"]
        info = [f"Service-User: {s['user']}   Schlüssel: {s['key']}",
                f"Standard-Jumphost: {s['jumphost'] or '–'}   Timeout: {s['connect_timeout']} s",
                f"Tunnel: Satellit 127.0.0.1:{r['tunnel_port']}  ->  {r['listen_host']}:{r['listen_port']} (Repo)"]
        k = menu("SSH & Tunnel", [
            ("1", "SSH-Einstellungen bearbeiten"),
            ("2", "Tunnel / Repo-Ports bearbeiten"),
            ("3", "Öffentlichen Schlüssel anzeigen"),
            ("4", "Neuen Schlüssel erzeugen"),
        ], info=info)
        if k is None:
            return
        if k == "1":
            setup.edit_ssh(ctx.cfg)
            ctx.save()
        elif k == "2":
            setup.edit_tunnel(ctx.cfg)
            ctx.save()
            print(yellow("Hinweis: Bei geändertem Tunnel-Port Master/Kunden neu vorbereiten (Paketquellen)."))
            pause()
        elif k == "3":
            print(setup.pubkey(ctx.cfg) or red("Kein Schlüssel vorhanden"))
            pause()
        elif k == "4":
            print(yellow("Achtung: Danach müssen alle Systeme neu vorbereitet werden."))
            if ask_yes("Fortfahren?", False):
                ctx.cfg["ssh"]["key"] = ask("Pfad für den neuen Schlüssel", ctx.cfg["ssh"]["key"] + "-neu")
                setup.ensure_ssh_key(ctx.cfg, ask_first=False)
                ctx.save()
            pause()


# ================================================================ Repository
def _choose_profile(repo, title="Betriebssystem"):
    profs = repo.profiles()
    if not profs:
        print(red("Noch keine Betriebssysteme erfasst."))
        return None
    if len(profs) == 1:
        return profs[0]
    header(title)
    for i, p in enumerate(profs, 1):
        print(f"  {i}) {p['id']}  ({p['label']})")
    n = ask("Nummer", validate=lambda x: None if x.isdigit() and 1 <= int(x) <= len(profs) else "Nummer")
    return profs[int(n) - 1]


def repo_menu(ctx):
    while True:
        log, remote, api, repo, upd = ctx.tools()
        log.echo = False
        info = []
        from .release import fmt_snapshot
        for p in repo.profiles():
            t = repo.current_snapshot(p, TEST)
            info.append(f"{p['label']:<26} Repo 2: {fmt_snapshot(repo.current_snapshot(p, PROD))}  "
                        f"Checkmk: {', '.join(repo.repo_versions(p, PROD)) or '–'}")
            info.append(dim(f"{'':<26} Repo 1: {fmt_snapshot(t) if t else 'leer'}  "
                            f"Checkmk: {', '.join(repo.repo_versions(p, TEST)) or '–'}"))
        info = info or [red("Noch keine Betriebssysteme erfasst – Punkt 2 ausführen.")]
        info.append(dim(f"Checkmk-Edition: {ctx.cfg['checkmk']['edition']}   apt-Umfang: {ctx.cfg['repo']['filter_mode']}"))
        k = menu("Repository", [
            ("1", "Jetzt aktualisieren (Systeme erfassen, Checkmk prüfen, Spiegel synchronisieren)"),
            ("2", "Systeme erfassen (OS, Pakete, Checkmk-Version)"),
            ("3", "OS-Stände anzeigen / in Repo 2 veröffentlichen (Rollback)"),
            ("4", "Alte Repo-Stände aufräumen"),
            ("5", "Checkmk: nach neuen Versionen suchen (Patch + Major)"),
            ("6", "Checkmk: bestimmte Version laden"),
            ("7", "Betriebssysteme / Spiegel-Adressen"),
            ("8", "Einstellungen (Umfang, Checkmk-Edition, Major-Updates, Backups)"),
            ("9", "Checkmk-Pakete im Repo: anzeigen, löschen, bereinigen"),
        ], info=info)
        if k is None:
            return
        if k == "1":
            _run_logged(ctx, "repo-sync", lambda lg, r, a, rp, u: repo_sync(ctx.cfg, lg, r, a, rp, u, manual=True))
        elif k == "2":
            _run_logged(ctx, "erfassen", lambda lg, r, a, rp, u: u.inventory_all(pending=True))
        elif k == "3":
            p = _choose_profile(repo)
            if not p:
                pause()
                continue
            from .release import STATUS, Releases, data, fmt_snapshot
            snaps = sorted(set(repo.snapshots(p, TEST)) | set(repo.snapshots(p, PROD) if p["family"] != "apt" else []),
                           key=lambda x: repo.snapshot_time(p, x) or "")
            cur, tcur = repo.current_snapshot(p, PROD), repo.current_snapshot(p, TEST)
            entries = data()["os"].get(p["id"], {})
            header(f"Repo-Stände {p['id']}")
            table(["Nr", "Stand", "Status", ""],
                  [[i, fmt_snapshot(s_), STATUS.get((entries.get(s_) or {}).get("status"), "–"),
                    (green("Repo 2 ") if s_ == cur else "") + (dim("Repo 1") if s_ == tcur else "")]
                   for i, s_ in enumerate(snaps, 1)])
            if snaps and ask_yes("Einen Stand in Repo 2 veröffentlichen (Freigabe bzw. Rollback)?", False):
                n = ask("Nummer", validate=lambda x: None if x.isdigit() and 1 <= int(x) <= len(snaps) else "Nummer")
                snap = snaps[int(n) - 1]
                e = entries.get(snap) or {}
                untested = e.get("status") != "test_ok" and not e.get("release")
                if untested and not ask_yes("Dieser Stand wurde nie getestet oder freigegeben. Trotzdem freigeben?",
                                            False):
                    continue
                _run_logged(ctx, "freigabe", lambda lg, r, a, rp, u: Releases(rp).release_os(
                    p["id"], snap, allow_untested=True, comment="Menü 5 → 1 → 3 (ältere Stände)"))
            else:
                pause()
        elif k == "4":
            from .release import Releases
            _run_logged(ctx, None, lambda lg, r, a, rp, u: Releases(rp).cleanup_all() >= 0)
        elif k == "5":
            def chk(lg, r, a, rp, u):
                v = master_version(ctx.cfg, a, u)
                rp.check_checkmk(v, download=ask_yes("Gefundene Versionen gleich ins Repo laden?", True))
                return True
            _run_logged(ctx, None, chk)
        elif k == "6":
            v = ask("Version (z. B. 2.5.0p15, Enter = abbrechen)", "", required=False,
                    validate=lambda s_: None if vbase(s_) == s_ else "Format 2.5.0p15")
            if v:
                _run_logged(ctx, "checkmk-download",
                            lambda lg, r, a, rp, u: "fehler" not in rp.fetch_version(v).values())
        elif k == "7":
            profiles_menu(ctx)
        elif k == "8":
            setup.edit_repo(ctx.cfg)
            ctx.save()
        elif k == "9":
            checkmk_pkg_menu(ctx)


def checkmk_pkg_menu(ctx):
    while True:
        log, remote, api, repo, upd = ctx.tools()
        log.echo = False
        rows = repo.checkmk_usage()
        header("Checkmk-Pakete im Repo")
        table(["Nr", "Betriebssystem", "Version", "Edition", "Größe", "Status"],
              [[i, u["profile"], u["version"], u["edition"], f"{u['size'] / 1e6:.0f} MB",
                (yellow("entbehrlich – ") if u["removable"] else green("behalten – ")) + u["reason"]]
               for i, u in enumerate(rows, 1)])
        if not rows:
            print(dim("  Keine Checkmk-Pakete im Repo."))
        print(dim(f"  Automatisch bereinigen: {'ja' if ctx.cfg['checkmk'].get('repo_cleanup', True) else 'nein'} "
                  "(nach Repo-Sync und nach Checkmk-Updates)"))
        k = menu("Aktion", [("1", "Paket löschen"), ("2", "Alle entbehrlichen Pakete löschen")])
        if k is None:
            return
        if k == "1" and rows:
            n = ask("Nummer (Enter = abbrechen)", "", required=False,
                    validate=lambda x: None if x.isdigit() and 1 <= int(x) <= len(rows) else "Nummer")
            if not n:
                continue
            u = rows[int(n) - 1]
            warn = "" if u["removable"] else f" ACHTUNG: {u['reason']}."
            _run_logged(ctx, "repo-bereinigen",
                        lambda lg, r, a, rp, up: rp.delete_checkmk(rp.profile(u["profile"]), u["edition"], u["version"]),
                        confirm=f"{u['version']} ({u['edition']}) für {u['profile']} löschen?{warn}")
        elif k == "2":
            _run_logged(ctx, "repo-bereinigen", lambda lg, r, a, rp, up: rp.cleanup_checkmk() >= 0)


def profiles_menu(ctx):
    while True:
        profs = list(ctx.cfg["os_profiles"].values())
        inv = load_state().get("inventory", {})
        header("Betriebssysteme / Spiegel")
        print(dim("  Profile entstehen automatisch, sobald ein System erfasst wird."))
        table(["Nr", "Profil", "System", "Art", "Systeme", "Spiegel", "Aktiv"],
              [[i, p["id"], p["label"], p["family"],
                sum(1 for x in inv.values() if x.get("profile") == p["id"]),
                len(p.get("mirrors") or [r for r in p.get("repos", []) if r.get("enabled", True)]),
                green("ja") if p.get("enabled", True) else yellow("nein")]
               for i, p in enumerate(profs, 1)])
        if not profs:
            pause()
            return
        k = ask("Nummer bearbeiten (Enter = zurück)", "", required=False,
                validate=lambda x: None if not x or (x.isdigit() and 1 <= int(x) <= len(profs)) else "Nummer")
        if not k:
            return
        profile_edit(ctx, profs[int(k) - 1])


def profile_edit(ctx, p):
    while True:
        lst = p["mirrors"] if p["family"] == "apt" else p["repos"]
        info = [f"{p['label']}  ({p['family']}, Checkmk-Kennung {p['cmk_tag']})"]
        if p.get("note"):
            info.append(yellow(p["note"]))
        for i, e in enumerate(lst, 1):
            if p["family"] == "apt":
                info.append(f"{i}) {e['dist']:<20} {e['url']}  [{' '.join(e.get('components', []))}]")
            else:
                info.append(f"{i}) {e['name']:<12} {e['url']}  {'' if e.get('enabled', True) else yellow('(aus)')}")
        if p["family"] != "apt":
            from . import rpmsig
            fprs = rpmsig.pinned(p["id"])
            info.append(dim("Herstellerschlüssel (Signaturprüfung): "
                            + (", ".join(f[-16:] for f in fprs) if fprs else "noch nicht geladen")))
        k = menu(f"Profil {p['id']}", [
            ("1", "Eintrag bearbeiten"), ("2", "Eintrag hinzufügen"), ("3", "Eintrag entfernen"),
            ("4", "Eintrag an/aus" if p["family"] != "apt" else "Komponenten ändern"),
            ("5", "Profil deaktivieren" if p.get("enabled", True) else "Profil aktivieren"),
        ] + ([("6", "Herstellerschlüssel (Signaturprüfung der Pakete)")] if p["family"] != "apt" else []),
            info=info)
        if k is None:
            ctx.save()
            return
        if k == "6" and p["family"] != "apt":
            vendor_keys_edit(ctx, p)
            continue
        pick = None
        if k in ("1", "3", "4") and lst:
            n = ask("Nummer", validate=lambda x: None if x.isdigit() and 1 <= int(x) <= len(lst) else "Nummer")
            pick = lst[int(n) - 1]
        if k == "1" and pick:
            pick["url"] = ask("URL", pick["url"])
            if p["family"] == "apt":
                pick["dist"] = ask("Distribution (Suite)", pick["dist"])
        elif k == "2":
            if p["family"] == "apt":
                lst.append({"dist": ask("Distribution (Suite)"), "url": ask("URL"),
                            "components": ask("Komponenten", "main").split()})
            else:
                lst.append({"name": ask("Name (kurz, ohne Leerzeichen)", validate=setup.v_name),
                            "url": ask("URL (inkl. ggf. Token)"), "enabled": True})
        elif k == "3" and pick and ask_yes("Wirklich entfernen?", False):
            lst.remove(pick)
        elif k == "4" and pick:
            if p["family"] == "apt":
                pick["components"] = ask("Komponenten", " ".join(pick.get("components", []))).split()
            else:
                pick["enabled"] = not pick.get("enabled", True)
        elif k == "5":
            p["enabled"] = not p.get("enabled", True)
        ctx.save()


def vendor_keys_edit(ctx, p):
    from . import rpmsig
    while True:
        fprs = rpmsig.pinned(p["id"])
        info = [f"Quelle: {x}" for x in p.get("gpg_keys", [])] or [yellow("Keine Schlüssel-Adresse hinterlegt")]
        info += [f"Fingerabdruck: {f}" for f in fprs] or [dim("Noch nicht geladen – passiert beim nächsten Repo-Sync")]
        info.append(dim("Fingerabdrücke einmal mit der Seite des Herstellers vergleichen."))
        k = menu(f"Herstellerschlüssel {p['id']}", [
            ("1", "Adresse hinzufügen (https://... oder Datei auf dem Update-Server)"),
            ("2", "Adresse entfernen"),
            ("3", "Schlüssel jetzt laden und anzeigen"),
            ("4", "Gespeicherte Schlüssel verwerfen (beim nächsten Sync neu laden)"),
        ], info=info)
        if k is None:
            return
        if k == "1":
            src = ask("Adresse oder Datei", validate=lambda x: None if x.startswith("https://") or x.startswith("/")
                      else "https://... oder absoluter Dateipfad")
            p.setdefault("gpg_keys", []).append(src)
        elif k == "2" and p.get("gpg_keys"):
            n = ask("Nummer", validate=lambda x: None if x.isdigit() and 1 <= int(x) <= len(p["gpg_keys"]) else "Nummer")
            p["gpg_keys"].pop(int(n) - 1)
        elif k == "3":
            try:
                rpmsig.ensure_keys(p, Log())
                print(green("Geladen:"), ", ".join(rpmsig.pinned(p["id"])))
            except rpmsig.VendorKeyError as e:
                print(red(str(e)))
            pause()
        elif k == "4" and ask_yes("Gespeicherte Schlüssel verwerfen?", False):
            rpmsig.reset_keys(p["id"])
        ctx.save()


def master_version(cfg, api, upd):
    v, _ = api.version()
    if not v and cfg["master"].get("host"):
        v = upd.site_version(config.master_target(cfg))
    return v


def repo_sync(cfg, log, remote, api, repo, upd, manual=False):
    """Täglicher Lauf: Systeme erfassen, neue Checkmk-Versionen und OS-Stände in Repo 1 laden,
    automatische Freigaben prüfen, aufräumen."""
    from .notify import Notifier
    from .release import Releases
    log.step("Systeme erfassen")
    upd.inventory_all()
    unreachable = [n for n, (st, _) in (upd.reports[-1][1].items() if upd.reports else []) if st is False]
    rel = Releases(repo)
    rel.migrate()
    from .osupgrade import OsUpgrade, entries as upgrade_entries
    osu = OsUpgrade(upd)
    try:
        osu.discover()                    # neue OS-Major-Version? Ziel-OS als Profil anlegen (wird gespiegelt)
    except Exception as e:
        log.warn(f"OS-Upgrades: Erkennung fehlgeschlagen: {e}")
    log.step("Herstellersignaturen prüfen (Checkmk-Pakete in Ablage und Repo)")
    sig_bad = repo.verify_store()
    log.step("Checkmk-Versionen prüfen")
    errs_before = log.errors
    res = repo.check_checkmk(master_version(cfg, api, upd))
    cmk_failed = log.errors > errs_before
    log.step("Spiegel synchronisieren (neue Stände in Repo 1)")
    ok = repo.sync()
    from .notify import announce_new, os_major_check, remind_waiting
    announce_new(cfg, log, repo, repo.dry)            # sofort melden, was neu in Repo 1 ist
    if any(e.get("status") != "nicht_moeglich" for e in upgrade_entries().values()):
        log.step("OS-Upgrades: Ziel-OS und Checkmk-Pakete dafür")
        try:
            osu.after_sync()
        except Exception as e:
            log.warn(f"OS-Upgrades: {e}")
    lab_ok = True
    if cfg["labtest"].get("auto", True) and upd.labs():
        log.step("Labortest (neue Stände auf den Labor-Systemen)")
        from .labtest import LabTest
        lab_ok = LabTest(upd).auto()
        if any(e.get("status") == "neu" and not e.get("note") for e in upgrade_entries().values()):
            log.step("Labortest OS-Upgrade (ein Labor-System mit dem alten OS wird umgestellt)")
            lab_ok = osu.run_open_labtests() and lab_ok
    log.step("Freigaben prüfen (automatische Freigabe nach den Regeln)")
    rel.auto_release()
    log.step("Aufräumen (Aufbewahrung je Repo)")
    rel.cleanup_all()
    remind_waiting(cfg, log, repo, repo.dry)
    os_major_check(cfg, log, repo.dry)
    if not repo.dry:
        update_state(lambda s: s.update({"repo_sync_result": {"time": now().isoformat(timespec="seconds"), "ok": ok}}))
    if not repo.dry:
        update_state(lambda s: s.update({"checkmk_check": {"time": now().isoformat(timespec="seconds"), **res}}))
        upd.save_plan()           # nach Sync und Freigaben: was das nächste Wartungsfenster wirklich tut
    nt = Notifier(cfg, log, repo.dry)
    repo.flush_sig_alerts()             # eigene, sofortige Meldung (unabhaengig von 'nur bei Problemen')
    problems = []
    if sig_bad < 0:
        problems.append("Signaturprüfung der Checkmk-Pakete nicht möglich (gpg vorhanden? Checkmk-Schlüssel "
                        "ladbar?) – betroffene Pakete werden nicht ausgerollt")
    elif sig_bad:
        problems.append(f"{sig_bad} Checkmk-Paket(e) ohne gültige Signatur aussortiert")
    if not ok:
        problems.append("OS-Spiegel konnten nicht aktualisiert werden")
    if cmk_failed:
        problems.append("Checkmk-Versionssuche bzw. -Download fehlgeschlagen (download.checkmk.com erreichbar? "
                        "Zugangsdaten?)")
    if not lab_ok:
        problems.append("Labortest fehlgeschlagen (eigene Meldung mit Details)")
    hints = [f"{n}: nicht erreichbar – Paketliste/Version nicht aktualisiert" for n in unreachable]
    if problems or hints:
        nt.report("repo-sync", not problems, [], problems + hints + [f"Log: {log.path}"], manual)
    return ok and not cmk_failed


# ================================================================ Updates
UPDATES_HELP = [
    "Normalerweise laufen Updates automatisch im Wartungsfenster (Menü 4). Hier startest du sie sofort.",
    "Vorprüfung  – testet SSH, sudo, Uhrzeit, Tunnel zum Repo und freien Platz auf allen Systemen",
    "OS-Update   – Betriebssystem-Pakete aus Repo 2 einspielen (Kunden gleichzeitig, Master zuletzt)",
    "Checkmk     – Remote Sites auf die freigegebene Version, danach der Master (mit Backup und Rollback)",
    "Wartungslauf – beides nacheinander, wie im Wartungsfenster",
    "Ein einzelnes System aktualisierst du unter Menü 2 → System auswählen.",
]


def updates_menu(ctx):
    while True:
        k = menu("Updates jetzt ausführen", [
            ("1", "Vorprüfung aller Systeme", "SSH, sudo, Uhrzeit, Tunnel, Platz"),
            ("2", "OS-Update", "alle Kunden, danach der Master"),
            ("3", "Checkmk-Update", "alle Remote Sites, danach der Master"),
            ("4", "Kompletter Wartungslauf jetzt", "OS + Checkmk, ohne auf das Fenster zu warten"),
            ("5", "Einzelnes System", "→ Menü 2 Systeme"),
        ], info=[f"Testmodus (Dry-Run): {green('EIN') if ctx.dry else 'AUS'} – im Testmodus wird nichts verändert."],
            help=UPDATES_HELP)
        if k is None:
            return
        if k == "1":
            _run_logged(ctx, None, lambda lg, r, a, rp, u: u.check_all())
        elif k == "2":
            _run_logged(ctx, "update-os", lambda lg, r, a, rp, u: u.os_update_all(
                include_master=ctx.cfg["schedule"]["include_master_os"]),
                "OS-Updates für alle aktiven Kunden (und Master) jetzt ausführen?")
        elif k == "3":
            _run_logged(ctx, "update-checkmk", lambda lg, r, a, rp, u: u.checkmk_update_all(),
                        "Checkmk-Update aller Remote Sites und danach des Masters jetzt ausführen?")
        elif k == "4":
            _run_logged(ctx, "maintenance", lambda lg, r, a, rp, u: u.maintenance(force=True),
                        "Kompletten Wartungslauf jetzt starten?")
        elif k == "5":
            systems_menu(ctx)


def lab_system_menu(ctx, t):
    while True:
        info = [f"{bold(t['name'])}  {t['host']}  Site: {t.get('site') or '–'}"
                + (f"  REST-API: {t['api_url']}" if t.get("api_url") else ""),
                f"Status: {'aktiv' if t.get('enabled', True) else 'deaktiviert'}"
                + (f"   Notiz: {t['notes']}" if t.get("notes") else "")]
        k = menu(f"Labor-System {t['name']}", [
            ("1", "Bearbeiten"),
            ("2", "Deaktivieren" if t.get("enabled", True) else "Aktivieren"),
            ("3", "Verbindung testen (Vorprüfung)"),
            ("4", "Vorbereiten (Skript erzeugen / automatisch ausführen)"),
            ("5", "System erfassen (OS, Pakete, Checkmk)"),
            ("9", "Löschen"),
        ], info=info)
        if k is None:
            return
        tt = dict(t, role="labor")
        if k == "1":
            before = (t["host"], t.get("ssh_port"), t.get("jumphost"))
            setup.edit_lab(ctx.cfg, t)
            ctx.save()
            if before != (t["host"], t.get("ssh_port"), t.get("jumphost")):
                from . import onboarding
                onboarding.forget(t["name"])
        elif k == "2":
            t["enabled"] = not t.get("enabled", True)
            ctx.save()
        elif k == "3":
            _run_logged(ctx, None, lambda log, r, a, rp, u: u.check_all([t["name"]]))
        elif k == "4":
            prepare_dialog(ctx, tt)
        elif k == "5":
            _run_logged(ctx, None, lambda log, r, a, rp, u: u.inventory_all([t["name"]], pending=True))
        elif k == "9":
            if ask_yes(f"Labor-System {t['name']} wirklich löschen (nur aus der Konfiguration)?", False):
                ctx.cfg["lab_systems"].remove(t)
                ctx.save()
                from . import onboarding
                onboarding.forget(t["name"])
                return


def labtest_dialog(ctx):
    from .labtest import LabTest
    from .release import STATUS, data
    if not ctx.cfg.get("lab_systems"):
        print(yellow("  Noch kein Labor-System angelegt (Menü 2 → l)."))
        pause()
        return
    kind = ask_choice("Was testen?", [("offen", "alles Offene (wie nach dem Repo-Sync)"),
                                      ("checkmk", "eine Checkmk-Version"), ("os", "einen OS-Stand")], "offen")
    if kind == "offen":
        _run_logged(ctx, "labortest", lambda lg, r, a, rp, u: LabTest(u).run_open(),
                    "Labortest starten? Die Labor-Systeme werden dabei aktualisiert (ggf. Neustart).")
        return
    d = data()
    if kind == "checkmk":
        cands = sorted([e for e in d["checkmk"].values() if e.get("in_test", True) and e.get("status") != "geloescht"
                        and e["edition"] == ctx.cfg["checkmk"]["edition"]], key=lambda e: vparse(e["version"]))
        if not cands:
            print(dim("  Keine Checkmk-Version in Repo 1."))
            pause()
            return
        table(["Nr", "Version", "Status"], [[i, e["version"], STATUS.get(e["status"], e["status"])]
                                           for i, e in enumerate(cands, 1)])
        n = ask("Nummer (Enter = abbrechen)", "", required=False,
                validate=lambda x: None if x.isdigit() and 1 <= int(x) <= len(cands) else "Nummer")
        if not n:
            return
        e = cands[int(n) - 1]
        prod = ask_yes("Labor-Site vorher auf den Produktivstand (Stand der Kunden) zurücksetzen? "
                       "Nein = ab dem im Labor installierten Stand", ctx.cfg["labtest"].get("start") == "produktiv")
        start = "produktiv" if prod else "labor"
        _run_logged(ctx, "labortest", lambda lg, r, a, rp, u: LabTest(u).checkmk(e["version"], e["edition"], start)
                    is not False, f"Checkmk {e['version']} jetzt im Labor testen? Die Version bleibt danach installiert.")
    else:
        p = _choose_profile(Ctx(ctx.cfg).tools()[3])
        if not p:
            return
        _run_logged(ctx, "labortest", lambda lg, r, a, rp, u: LabTest(u).os(p["id"]) is not False,
                    f"Aktuellen Stand von {p['id']} in Repo 1 jetzt im Labor testen (ggf. Neustart)?")


def lab_reset_dialog(ctx):
    """Labor-Site von Hand auf eine ältere Version setzen (z. B. wenn bei eigenen Tests etwas kaputtging)."""
    from .labtest import LabTest
    from .labtest import overview as lab_overview
    labs = [r for r in lab_overview(ctx.cfg) if r["site"] and r["enabled"]]
    if not labs:
        print(yellow("  Kein Labor-System mit Site (Menü 2 → l)."))
        pause()
        return
    header("Labor zurücksetzen")
    print("  Was im Labor installiert ist, bleibt dort, bis eine neuere Version kommt oder du es hier zurücksetzt")
    print("  (bzw. ein fehlgeschlagener Labortest es automatisch zurücknimmt).")
    for r in labs:
        print(f"    {r['name']:<16} Site {r['site']:<12} Checkmk {r['checkmk'] or '?':<12} {r['label'] or ''}")
    what = ask_choice("Was zurücksetzen?", [
        ("checkmk", "Checkmk-Site auf eine ältere Version (aus einem Backup im Labor; fehlt die Version im Repo,"
                    " wird sie geladen)"),
        ("os", "Betriebssystem auf einen älteren Stand derselben Major-Version (auch Downgrades)"),
        ("provide", "nur bereitstellen: Checkmk-Version für einen späteren Rollback in Repo 1 laden")], "checkmk")
    if what == "os":
        return _lab_reset_os_dialog(ctx, labs)
    if what == "provide":
        return _provide_dialog(ctx)
    print("  Setzt die Labor-Site auf eine ältere Checkmk-Version – aus einem Backup im Labor. Vorher wird der")
    print("  aktuelle Stand gesichert. Der nächste Labortest installiert die neue Version wieder darüber.")
    only = None
    if len(labs) > 1:
        raw = ask(f"Labor-System (Enter = alle: {', '.join(r['name'] for r in labs)})", "", required=False)
        only = [x.strip() for x in raw.split(",") if x.strip()] or None
        if only and any(x not in {r["name"] for r in labs} for x in only):
            print(red("  Unbekanntes Labor-System"))
            pause()
            return
    target = ask_choice("Zurück auf", [("vorher", "den Stand vor dem letzten Labortest (nächstältere Version mit Backup)"),
                                       ("produktiv", "den Produktivstand (neueste Version in Repo 2)"),
                                       ("version", "eine bestimmte Version")], "vorher")
    if target == "version":
        target = ask("Version (z. B. 2.5.0p24)", "", required=False,
                     validate=lambda x: None if not x or re.match(r"^\d+\.\d+\.\d+(?:p\d+)?$", x)
                     else "Format 2.5.0p24")
        if not target:
            return
    _run_logged(ctx, "labor", lambda lg, r, a, rp, u: LabTest(u).reset(only, target) is True,
                "Labor-Site jetzt zurücksetzen?")


def _lab_reset_os_dialog(ctx, labs):
    from .labtest import LabTest
    from .release import fmt_snapshot
    labs = [r for r in labs if r["profile"]]
    if len(labs) > 1:
        names = [r["name"] for r in labs]
        n = ask(f"Labor-System ({', '.join(names)})", names[0], validate=lambda x: None if x in names else "Name")
        labs = [r for r in labs if r["name"] == n]
    r = labs[0]
    print(f"  {r['name']}: {r['label']}")
    print(dim("  Zurück auf eine ältere Major-Version (z. B. von Ubuntu 26.04 auf 24.04) geht nur über einen Snapshot"))
    print(dim("  der VM. Hier: ein älterer Stand derselben Version – alle Pakete auf dessen Version (auch Downgrades)."))
    opts = [("produktiv", f"Produktivstand (Repo 2): {fmt_snapshot(r['os_prod']) if r['os_prod'] else '–'}")]
    if r["family"] == "apt":
        opts += [(s, f"Stand {fmt_snapshot(s)}" + (" (Produktivstand)" if s == r["os_prod"] else ""))
                 for s in r["os_snapshots"] if s != r["os_prod"]][:12]
    else:
        print(dim("  dnf/zypper: nur zurück auf den Produktivstand."))
    target = ask_choice("Zurück auf", opts, "produktiv")
    _run_logged(ctx, "labor", lambda lg, rr, a, rp, u: LabTest(u).reset_os([r["name"]], target) is not False,
                f"Betriebssystem von {r['name']} jetzt zurücksetzen? Vorher am besten einen Snapshot der VM.")


def _provide_dialog(ctx):
    from .release import Releases
    print(dim("  Lädt eine Checkmk-Version beim Hersteller (Signatur geprüft) nach Repo 1 – nur für Rollbacks im Labor,"))
    print(dim("  kein Release-Kandidat. Sie bleibt mindestens 7 Tage, solange sie installiert ist immer."))
    ver = ask("Version (z. B. 2.5.0p1)", "", required=False,
              validate=lambda x: None if not x or re.match(r"^\d+\.\d+\.\d+(?:p\d+)?$", x) else "Format 2.5.0p1")
    if not ver:
        return
    _run_logged(ctx, "freigabe", lambda lg, rr, a, rp, u: Releases(rp).provide_checkmk(ver, comment="von Hand"))


def _edit_labtest(ctx):
    lt = ctx.cfg["labtest"]
    lt["auto"] = ask_yes("Neue Stände nach dem Repo-Sync automatisch im Labor testen?", lt.get("auto", True))
    lt["checkmk"] = ask_yes("  Checkmk-Versionen testen?", lt.get("checkmk", True))
    lt["major"] = ask_yes("  Auch neue Checkmk-Major-Versionen testen (Freigabe bleibt trotzdem manuell)?",
                          lt.get("major", True))
    lt["os"] = ask_yes("  OS-Stände testen?", lt.get("os", True))
    lt["os_upgrade"] = ask_yes("  Neue OS-Major-Versionen (OS-Upgrade) auf EINEM Labor-System mit dem alten OS testen?"
                               " Es bleibt danach auf dem neuen OS.", lt.get("os_upgrade", True))
    print(dim("  Ausgangsstand: Standard ist der im Labor installierte Stand – die getestete Version bleibt installiert"))
    print(dim("  und die nächste wird darüber installiert. Alternativ jedes Mal vom Stand der Kunden (Produktivstand)."))
    lt["start"] = "produktiv" if ask_yes("Labor-Site vor jedem Checkmk-Test auf den Produktivstand zurücksetzen?",
                                          lt.get("start") == "produktiv") else "labor"
    lt["rollback"] = ask_yes("Technische Prüfung fehlgeschlagen: Labor-Site auf den Stand vor dem Update zurücksetzen?",
                             lt.get("rollback", True))
    lt["web_check"] = ask_yes("Nach dem Update prüfen, ob die Weboberfläche der Site antwortet?",
                              lt.get("web_check", True))
    ctx.save()


def lab_dialog(ctx):
    from .lab import Lab
    log, remote, api, repo, upd = ctx.tools()
    log.echo = False
    header("LABOR: Testsysteme zurücksetzen")
    print(red("  Nur für Testumgebungen! Setzt Sites/Pakete absichtlich auf einen alten Stand."))
    names = [c["name"] for c in ctx.cfg["customers"] if c.get("enabled", True)] + \
        ([ctx.cfg["master"]["name"]] if ctx.cfg["master"].get("host") else [])
    raw = ask(f"Systeme (Komma, Enter = alle: {', '.join(names)})", "", required=False)
    only = [x.strip() for x in raw.split(",") if x.strip()] or None
    if only and any(x not in names for x in only):
        print(red("  Unbekanntes System"))
        pause()
        return
    inv = load_state().get("inventory", {})
    cur = max((vbase(i.get("checkmk") or "") for i in inv.values() if i.get("checkmk")), default="", key=lambda v: vparse(v) or (0,))
    print(dim(f"  Suche ältere Versionen von {cur or '?'} beim Hersteller ..."))
    vs = Lab(upd).older_versions(cur) if cur else []
    print(f"  Verfügbar: {', '.join(vs) or 'keine'}")
    ver = ask("Checkmk-Zielversion (Enter = Checkmk nicht ändern)", "", required=False,
              validate=lambda s: None if not s or s in vs else "Bitte eine der angezeigten Versionen")
    os_pkgs = ask_yes("OS: harmlose Pakete auf Release-Stand zurücksetzen (erzeugt offene Updates)?", True)
    clear = ask_yes("Danach alle Checkmk-Pakete aus dem Repo löschen (Repo-Sync lädt neu)?", True)
    if not ver and not os_pkgs and not clear:
        return
    _run_logged(ctx, "labor", lambda lg, r, a, rp, u: Lab(u).rollback(only, ver or None, os_pkgs, clear),
                "Jetzt zurücksetzen? Jede Site wird vorher gesichert.")


def edition_dialog(ctx):
    from .osprofiles import EDITION_RANK, edition_change_allowed
    ck = ctx.cfg["checkmk"]
    header("Edition wechseln")
    print("  Alle Sites (Remote Sites zuerst, Master zuletzt) werden auf DIESELBE Version der neuen Edition")
    print("  umgestellt – mit Backup, Downtime und automatischem Rollback. Erlaubt ist nur ein Wechsel nach oben")
    print("  (z. B. community -> pro -> ultimate). Eine gültige Lizenz für die neue Edition ist Voraussetzung.")
    print(dim(f"  Aktuell: {ck['edition']}.  Bekannte Editionen: {', '.join(sorted(EDITION_RANK))}"))
    new = ask("Neue Edition (Enter = abbrechen)", "", required=False,
              validate=lambda x: None if not x or edition_change_allowed(ck["edition"], x)[0]
              else edition_change_allowed(ck["edition"], x)[1])
    if not new:
        return
    if new not in ("community", "raw"):
        p = setup.Path(setup.expand(ck["credentials_file"]))
        if not p.exists() or ask_yes("Download-Zugangsdaten (Checkmk-Kundenportal) neu eingeben?", False):
            setup.store_secret(ck["credentials_file"], "Zugang im Format user:passwort")
    log, remote, api, repo, upd = ctx.tools()
    log.echo = False
    print(dim("  Prüfe Voraussetzungen ..."))
    ok, reasons, _, ver = upd.edition_switch_check(new)
    if not ok:
        for r in reasons:
            print(red(f"  ! {r}"))
        pause()
        return
    print(green(f"  Voraussetzungen erfüllt: alle Sites auf {ver} ({ck['edition']})."))
    _run_logged(ctx, "edition", lambda lg, r, a, rp, u: u.edition_switch(new),
                f"Jetzt alle Sites von {ck['edition']} auf {new} {ver} umstellen?")


def teams_setup(ctx):
    """Teams-Kanal einrichten (auch aus 'Einrichtung abschließen' aufgerufen)."""
    from .notify import Notifier
    n = ctx.cfg["notify"]
    print(dim("  Webhook-URL aus Teams: Kanal -> ... -> Workflows -> 'Beim Empfang einer Webhookanforderung"))
    print(dim("  in einem Kanal posten'. Details: Hilfe, Kapitel 'Benachrichtigungen'."))
    setup.store_secret(n["teams_webhook_file"], "Webhook-URL (Eingabe unsichtbar)")
    n["teams"] = True
    n["mode"] = "always" if ask_yes("Nach JEDEM Lauf melden? (nein = nur bei Fehlern/Hinweisen)",
                                    n["mode"] == "always") else "problems"
    n["manual_runs"] = ask_yes("Auch Läufe melden, die im Menü gestartet werden?", n.get("manual_runs", False))
    ctx.save()
    if ask_yes("Jetzt eine Testnachricht senden?", True):
        ok, err = Notifier(ctx.cfg, Log(), ctx.dry).send("Testnachricht von updatemanager-checkmk", "ok",
                                                         ["Die Teams-Benachrichtigung ist eingerichtet."])
        print(green("  Gesendet – bitte im Teams-Kanal prüfen.") if ok else red(f"  Fehler: {err}"))


def notify_menu(ctx):
    from .notify import LOCAL_CHECK_PATH, LOCAL_CHECK_SCRIPT, Notifier, localcheck_lines
    while True:
        n = ctx.cfg["notify"]
        nt = Notifier(ctx.cfg, Log(), ctx.dry)
        lc = setup.Path(LOCAL_CHECK_PATH).exists()
        info = [f"Teams: {green('aktiv') if nt.enabled else yellow('aus')}"
                + (f"  ({'nach jedem Lauf' if n['mode'] == 'always' else 'nur bei Problemen'}"
                   f"{', auch manuelle Läufe' if n.get('manual_runs') else ''})" if nt.enabled else ""),
                f"Checkmk-Services auf diesem Server: {green('eingerichtet') if lc else yellow('nicht eingerichtet')}"]
        k = menu("Benachrichtigungen", [
            ("1", "Teams-Kanal einrichten / ändern"),
            ("2", "Teams: Testnachricht senden"),
            ("3", "Teams ausschalten" if nt.enabled else "Teams einschalten"),
            ("4", "Checkmk: Status-Services einrichten (Local Check)"),
            ("5", "Checkmk: aktuelle Ausgabe anzeigen"),
            ("6", "Checkmk: Status-Services entfernen"),
            ("7", "Meldungen: neue Stände, Labortest, Erinnerung, neue OS-Major-Version"),
        ], info=info)
        if k is None:
            return
        if k == "1":
            teams_setup(ctx)
            pause()
        elif k == "2":
            ok, err = nt.send("Testnachricht von updatemanager-checkmk", "ok", ["Die Teams-Benachrichtigung funktioniert."])
            print(green("  Gesendet – bitte im Teams-Kanal prüfen.") if ok else red(f"  Fehler: {err}"))
            pause()
        elif k == "3":
            n["teams"] = not n.get("teams", False)
            ctx.save()
        elif k == "4":
            if not setup.Path("/usr/lib/check_mk_agent").exists():
                print(red("  Auf diesem Server ist kein Checkmk-Agent installiert."))
                print("  Zuerst den Agenten installieren und den Server als Host in Checkmk anlegen –")
                print("  siehe Hilfe, Kapitel 'Benachrichtigungen'.")
                pause()
                continue
            run(["sudo", "mkdir", "-p", "/usr/lib/check_mk_agent/local"], interactive=True)
            if sudo_write(LOCAL_CHECK_PATH, LOCAL_CHECK_SCRIPT) == 0 and \
                    run(["sudo", "chmod", "755", LOCAL_CHECK_PATH], interactive=True)[0] == 0:
                n["checkmk_localcheck"] = True
                ctx.save()
                print(green(f"  Eingerichtet: {LOCAL_CHECK_PATH}"))
                print("  Jetzt im Master beim Host dieses Servers 'Service discovery' ausführen und die neuen")
                print("  Services 'Updatemanager ...' übernehmen, dann 'Activate changes'.")
            else:
                print(red("  Einrichten fehlgeschlagen"))
            pause()
        elif k == "5":
            for line in localcheck_lines(ctx.cfg):
                st = line.split(" ", 1)[0]
                print({"0": green, "1": yellow, "2": red}.get(st, str)(f"  {line}"))
            pause()
        elif k == "7":
            print(dim("  Diese Meldungen kommen sofort und unabhängig von 'nur bei Problemen'."))
            n["new_versions"] = ask_yes("Neue Checkmk-Versionen und OS-Stände in Repo 1 melden?",
                                        n.get("new_versions", True))
            n["test_results"] = ask_yes("Ergebnis jedes Labortests melden?", n.get("test_results", True))
            n["remind_days"] = ask_int("Erinnern, wenn eine Freigabe so viele Tage wartet (0 = nie)",
                                       int(n.get("remind_days", 3)), 0, 60)
            n["os_major"] = ask_yes("Melden, wenn es für ein System eine neue OS-Major-Version gibt?",
                                    n.get("os_major", True))
            from .osprofiles import OS_LATEST
            cur = dict(OS_LATEST, **(n.get("os_latest") or {}))
            print(dim("  Neueste Major-Versionen: " + ", ".join(f"{k_}={v}" for k_, v in sorted(cur.items()))))
            if ask_yes("Eine dieser Versionen anpassen (z. B. erst melden, wenn Checkmk sie unterstützt)?", False):
                did = ask("Distribution (ID aus /etc/os-release, z. B. ubuntu)", validate=lambda x: None if x else "?")
                ver = ask("Neueste Major-Version (leer = Standard)", "", required=False)
                if ver:
                    n.setdefault("os_latest", {})[did] = ver
                else:
                    n.setdefault("os_latest", {}).pop(did, None)
            ctx.save()
        elif k == "6":
            run(["sudo", "rm", "-f", LOCAL_CHECK_PATH], interactive=True)
            n["checkmk_localcheck"] = False
            ctx.save()
            print(green("  Entfernt. Im Master die Services per Discovery entfernen."))
            pause()


# ================================================================ Logs
def logs_menu(ctx):
    files = sorted(LOG_DIR.glob("*.log"), reverse=True)[:25]
    header("Logs (neueste zuerst)")
    table(["Nr", "Datei", "Größe"], [[i, f.name, f"{f.stat().st_size // 1024} KB"] for i, f in enumerate(files, 1)])
    if not files:
        pause()
        return
    n = ask("Nummer anzeigen (Enter = zurück)", "", required=False,
            validate=lambda s: None if not s or (s.isdigit() and 1 <= int(s) <= len(files)) else "Nummer")
    if n:
        page(files[int(n) - 1])


# ================================================================ System
def system_menu(ctx):
    while True:
        k = menu("System einrichten / prüfen", [
            ("1", "Prüfen"),
            ("2", "Einrichtung ausführen (Pakete, aptly, nginx, GPG, NTP)"),
            ("3", "Einrichtungsassistent erneut starten"),
        ], info=["Update-Server = dieser Rechner (Repo + Steuerung)."])
        if k is None:
            return
        if k == "1":
            setup.system_check(ctx.cfg, Log())
            pause()
        elif k == "2":
            setup.system_setup(ctx.cfg, Log("einrichtung"))
            ctx.save()
            pause()
        elif k == "3":
            ctx.cfg = setup.wizard(ctx.cfg)


# ================================================================ Hauptmenue
def web_menu(ctx):
    from . import webui
    while True:
        active = webui._timer_active(webui.UNIT)
        users = sorted(webui._load_users())
        w = ctx.cfg["web"]
        info = [f"Status: {green('eingeschaltet') if active else yellow('ausgeschaltet')}   Adresse: {webui.url_of(ctx.cfg)}",
                f"Benutzer: {', '.join(users) or red('keiner')}   HTTPS: {'an' if w.get('tls') else 'aus'}",
                dim("Die Oberfläche bietet dieselben Funktionen wie dieses Menü – im Browser.")]
        k = menu("Weboberfläche", [
            ("1", "Ausschalten" if active else "Einschalten"),
            ("2", "Benutzer anlegen / Passwort ändern"),
            ("3", "Im Netz freigeben / nur lokal (Adresse, Port)"),
            ("4", "HTTPS-Zertifikat erzeugen"),
            ("5", "Benutzer entfernen"),
        ], info=info)
        if k is None:
            return
        if k == "1":
            webui.web_off() if active else webui.web_on(ctx.cfg)
            pause()
        elif k == "2":
            user = ask("Benutzername", users[0] if users else None, validate=config.v_name)
            webui.set_password(user, webui._ask_password(user))
            print(green(f"  Passwort für {user} gespeichert."))
            pause()
        elif k == "3":
            print(dim("  127.0.0.1 = nur auf diesem Server (Zugriff per SSH-Tunnel), 0.0.0.0 = aus dem Netz erreichbar."))
            w["listen"] = ask("Adresse", w["listen"], validate=lambda s: None if re.fullmatch(r"[0-9a-fA-F.:]+", s) else "IP-Adresse")
            w["port"] = ask_int("Port", w["port"], 1, 65535)
            ctx.save()
            if w["listen"] not in ("127.0.0.1", "::1") and not w.get("tls"):
                print(yellow("  Ohne HTTPS gehen Passwörter im Klartext übers Netz – Punkt 4 empfohlen."))
            if active:
                run(["sudo", "systemctl", "restart", webui.UNIT], interactive=True)
            print(green(f"  Gespeichert: {webui.url_of(ctx.cfg)}"))
            pause()
        elif k == "4":
            webui.web_tls(ctx.cfg)
            pause()
        elif k == "5" and users:
            user = ask("Welcher Benutzer?", validate=lambda s: None if s in users else "Unbekannt")
            webui.cli(ctx.cfg, ["deluser", user])
            pause()


def help_menu():
    from . import helpview
    secs = helpview.sections()
    if not secs:
        helpview.show_all()
        pause()
        return
    while True:
        items = [(str(i), t) for i, (t, _) in enumerate(secs, 1)] + [("a", "Komplette Hilfe am Stück")]
        k = menu("Hilfe – Kapitel wählen", items)
        if k is None:
            return
        if k == "a":
            helpview.show_all()
        else:
            helpview.show(secs[int(k) - 1][1])


def setup_menu(ctx):
    from . import onboarding
    while True:
        complete = onboarding.print_checklist(ctx.cfg)
        k = menu("Einrichtung", [
            ("1", "Offene Schritte jetzt erledigen (geführt)"),
            ("2", "Checkliste neu prüfen (Verbindung zu allen Systemen testen)"),
        ], info=[green("Alles erledigt.") if complete else "Jeder Schritt lässt sich einzeln überspringen."])
        if k is None:
            return
        if k == "1":
            onboarding.finish(ctx)
            pause()
        elif k == "2":
            setup.test_api(ctx.cfg)
            run_job(ctx, None, lambda lg, r, a, rp, u: u.check_all())


OPEN_ST = ("neu", "test_ok", "test_fehler", "im_test")


def archive_dialog(ctx):
    from .archive import Exporter, Importer, export_dir, list_exports
    cfg = ctx.cfg
    rp = Ctx(cfg).tools()[3]
    ex = list_exports(rp)
    print(dim(f"  Exporte liegen unter {export_dir(rp)} (die letzten 5 bleiben)."))
    for e in ex:
        print(f"    {e['name']}  {e['size'] / 1e6:.1f} MB")
    what = ask_choice("Was tun?", [("export", "Exportieren"), ("import", "Importieren")], "export")
    if what == "export":
        kind = ask_choice("Welches Repo?", [("freigabe", "Repo 2 (Freigabe)"), ("test", "Repo 1 (Test)")],
                          "freigabe")
        p = _choose_profile(rp, "Betriebssystem (Enter = alle)") if ask_yes("Nur ein Betriebssystem?", False) else None
        only = ask_yes("Nur die Checkmk-Pakete (ohne OS-Spiegel, deutlich kleiner)?", False)
        fmt = ask_choice("Format", [("tar.gz", "tar.gz (kleiner)"), ("tar", "tar (schnell)")], "tar.gz")
        _run_logged(ctx, "export", lambda lg, r, a, rp_, u: Exporter(rp_).export(
            kind, p["id"] if p else None, only, fmt) is not None)
    else:
        path = ask("Pfad zum Archiv (.tar / .tar.gz)", validate=lambda x: None if Path(x).expanduser().is_file()
                   else "Datei nicht gefunden")
        kind = ask_choice("Ziel", [("test", "Repo 1 (Test)"),
                                   ("freigabe", "Repo 2 (Freigabe) – direkt freigeben")], "test")
        trust = ask("Fingerabdruck des exportierenden Servers (Enter = nur eigene Schlüssel)", "", required=False)
        note = ask("Kommentar (optional)", "", required=False)
        _run_logged(ctx, "import", lambda lg, r, a, rp_, u: Importer(rp_).run(
            str(Path(path).expanduser()), kind, trust, note), "Archiv jetzt prüfen und übernehmen?")


def _ask_policy(label, pol, with_lab):
    from .release import MODES
    pol["mode"] = ask_choice(f"{label}: Freigabe", [(m, t) for m, t in MODES.items()], pol.get("mode", "manuell"))
    if pol["mode"] != "manuell":
        pol["wait_days"] = ask_int("Wartezeit vor der automatischen Freigabe (Tage, 0 = sofort)",
                                   int(pol.get("wait_days", 0)), 0, 60)
    if with_lab and pol["mode"] == "nach_test":
        pol["ohne_labor"] = ask_choice("Wenn es für ein Betriebssystem kein Labor-System gibt", [
            ("manuell", "nur manuell freigeben"), ("ungetestet", "ohne Test freigeben")], pol.get("ohne_labor", "manuell"))
    return pol


def _edit_retention(ctx):
    ret = ctx.cfg["retention"]
    for kind, label in (("test", "Repo 1 (Test)"), ("freigabe", "Repo 2 (Freigabe)")):
        r = ret[kind]
        print(bold(f"  {label}"))
        r["checkmk_versions"] = ask_int("    Checkmk-Versionen behalten (je Edition)", int(r["checkmk_versions"]), 1, 200)
        r["os_snapshots"] = ask_int("    OS-Stände behalten (je Betriebssystem)", int(r["os_snapshots"]), 1, 500)
        r["max_age_days"] = ask_int("    Höchstalter in Tagen (0 = keins)", int(r.get("max_age_days") or 0), 0, 3650)
    print(dim("  Was auf einem System installiert ist oder gerade getestet wird, bleibt immer."))
    ctx.save()


MAIN_HELP = [
    "So ist das Programm aufgebaut:",
    "  1  Übersicht      – alle Systeme mit OS, offenen Updates, Checkmk-Version und was der nächste Lauf tut",
    "  f  Freigaben      – neue Versionen kommen erst in Repo 1 (Test). Was du (oder die Regel) freigibst,",
    "                      wandert nach Repo 2 (Freigabe) – nur das bekommen die Kunden.",
    "  2  Systeme        – Kunden, Master und Labor-Systeme anlegen, vorbereiten, testen",
    "  3  Updates jetzt  – sofort aktualisieren statt auf das Wartungsfenster zu warten",
    "  4  Zeitplan       – wann das Wartungsfenster ist und wann täglich der Repo-Sync läuft",
    "  5  Einstellungen  – Repository/Spiegel, SSH, Benachrichtigungen, Weboberfläche, Update-Server",
    "Oben steht immer, was auf dich wartet und wann das nächste Wartungsfenster ist. Die Liste wird bei",
    "jeder Rückkehr ins Hauptmenü neu gelesen (Enter zeigt sie neu an). a) Aktualisieren prüft dazu alle",
    "Systeme per SSH (Vorprüfung) und liest den Stand neu ein – Fehler, die nur an der Vorprüfung lagen",
    "(z. B. falsche Uhrzeit), verschwinden danach.",
    "Alles geht auch im Browser (Weboberfläche) und als Befehl: updatemanager-checkmk -h",
]


def _todo_lines(cfg, limit=6):
    """Kopf des Hauptmenüs: 'Wartet auf dich' und nächstes Wartungsfenster."""
    from .overview import next_run_text, todo
    lines = []
    try:
        items = todo(cfg)
    except Exception as e:          # Anzeige darf das Menue nie verhindern
        items = [{"level": "warn", "text": f"Übersicht nicht ermittelbar: {e}", "cli": ""}]
    where = {"f": "Menü f", "e": "Menü e", "2": "Menü 2", "6": "Menü 6", "1": "Menü 1", "f → u": "Menü f → u"}
    if items:
        lines.append(bold("Wartet auf dich:"))
        for it in items[:limit]:
            sym = {"bad": red("■"), "warn": yellow("▲"), "info": dim("◆")}[it["level"]]
            go = dim(f"  → {where.get(it['cli'], '')}") if it.get("cli") else ""
            lines.append(f"  {sym} {it['text']}{go}")
        if len(items) > limit:
            lines.append(dim(f"  … und {len(items) - limit} weitere (Menü 1)"))
    else:
        lines.append(green("✓ Nichts wartet auf dich."))
    try:
        lines.append(f"{bold('Nächstes Wartungsfenster:')} {next_run_text(cfg)}")
    except Exception:
        pass
    return lines


def _main_choice(ctx, info, n_open=0):
    from .release import data
    try:
        d = data()
        n_rel = sum(1 for e in d["checkmk"].values() if e.get("status") in ("neu", "test_ok", "test_fehler")
                    and e.get("in_test") is not False) + \
            sum(1 for lst in d["os"].values() if lst and lst[max(lst)].get("status") in ("neu", "test_ok", "test_fehler"))
    except Exception:
        n_rel = 0
    return menu("updatemanager-checkmk – Hauptmenü", [
        *([("e", red(f"Einrichtung abschließen ({n_open} offen)"), "führt durch alle offenen Schritte"), (None, "")]
          if n_open else []),
        ("1", "Übersicht", "Systeme, Repos, was als Nächstes passiert"),
        ("f", "Freigaben" + (yellow(f"  ({n_rel} offen)") if n_rel else ""), "Repo 1 (Test) → Repo 2 (Freigabe)"),
        ("2", "Systeme", "Kunden, Master und Labor-Systeme"),
        ("3", "Updates jetzt", "Vorprüfung, OS-/Checkmk-Update, Wartungslauf"),
        ("4", "Zeitplan", "Wartungsfenster und täglicher Repo-Sync"),
        ("5", "Einstellungen", "Repository, SSH, Benachrichtigungen, Weboberfläche, Update-Server"),
        ("6", "Logs", "Protokolle aller Läufe"),
        (None, ""),
        ("a", "Aktualisieren", "alle Systeme prüfen und den Stand neu einlesen"),
        ("h", "Hilfe", "ausführliche Anleitung nach Kapiteln"),
        ("t", f"Testmodus {'ausschalten' if ctx.dry else 'einschalten'}", "zeigt nur, was passieren würde"),
        *([] if n_open else [("e", "Einrichtung / Checkliste", "")]),
    ], back="Beenden", info=info, help=MAIN_HELP)


def main_menu(ctx, show_help):
    while True:
        cfg = ctx.cfg
        from . import onboarding
        try:
            n_open = len(onboarding.open_items(cfg))
        except Exception:
            n_open = 0
        info = _todo_lines(cfg)
        if ctx.dry:
            info.append(yellow("TESTMODUS (Dry-Run) AKTIV – es wird nichts verändert"))
        try:
            k = _main_choice(ctx, info, n_open)
        except Abort:
            return 0
        try:
            if k is None:
                return 0
            {"1": status_view, "2": systems_menu, "3": updates_menu, "4": schedule_menu,
             "5": settings_menu, "6": logs_menu, "f": releases_menu}.get(k, lambda c: None)(ctx)
            if k == "a":
                _run_logged(ctx, "erfassen", lambda lg, r, a, rp, u: u.refresh_all())
            elif k == "e":
                setup_menu(ctx)
            elif k == "t":
                ctx.dry = not ctx.dry
            elif k == "h":
                help_menu()
        except Abort:
            continue
        except Exception as e:  # Menue soll nie mit Traceback abstuerzen
            print(red(f"\nFehler: {e}"))
            pause()


# ================================================================ Systeme (Kunden, Master, Labor)
SYSTEMS_HELP = [
    "Hier stehen alle Systeme, die der Update-Server per SSH aktualisiert:",
    "  Master  – die zentrale Checkmk-Site. Wird immer als Letztes aktualisiert.",
    "  Kunde   – VM beim Kunden mit Remote Site (oder nur OS). Bekommt im Wartungsfenster Updates.",
    "  Labor   – Test-VM: bekommt alles aus Repo 1 (Test) und wird nur beim Labortest aktualisiert.",
    "Neues System: anlegen (n bzw. l) und gleich vorbereiten lassen – dafür braucht es einmal einen",
    "Admin-Login der VM. Danach steht in der Spalte Verbindung „OK“.",
    "Kanal: „nur Freigegebenes“ (Standard) = nur Repo 2; „auch Ungetestetes“ = zusätzlich Repo 1.",
]
CHANNEL_SHORT = {"freigabe": "nur Freigegebenes", "sofort": "auch Ungetestetes", "labor": "Labor (Repo 1+2)"}


def systems_menu(ctx):
    while True:
        cfg = ctx.cfg
        st = load_state()
        inv, pre = st.get("inventory", {}), st.get("preflight", {})
        systems = ([("Master", config.master_target(cfg))] if cfg["master"].get("host") else []) + \
            [("Kunde", c) for c in cfg["customers"]] + [("Labor", dict(t, role="labor")) for t in cfg.get("lab_systems", [])]
        rows = []
        for i, (role, t) in enumerate(systems, 1):
            info = inv.get(t["name"]) or {}
            pf = pre.get(t["name"])
            if not t.get("enabled", True):
                conn = dim("deaktiviert")
            elif not pf:
                conn = yellow("noch nicht geprüft")
            elif pf.get("ok"):
                conn = green("OK")
            else:
                conn = red("Fehler")
            rows.append([i, role, t["name"], t.get("host", ""), info.get("label") or dim("nicht erfasst"),
                         vbase(info.get("checkmk") or "") or ("–" if t.get("site") else dim("keine Site")),
                         CHANNEL_SHORT.get(config.channel_of(t), ""), conn])
        header("Systeme")
        table(["Nr", "Rolle", "Name", "Adresse", "Betriebssystem", "Checkmk", "Kanal", "Verbindung"], rows)
        print()
        opts = [f"{bold('n')}) Kunden anlegen", f"{bold('l')}) Labor-System anlegen"]
        if not cfg["master"].get("host"):
            opts.insert(0, f"{bold('m')}) Master eintragen")
        if systems:
            opts.append(f"{bold('1' if len(systems) == 1 else '1-' + str(len(systems)))}) System auswählen")
        print("  " + "   ".join(opts) + f"   {bold('?')}) Hilfe   {bold('0')}) Zurück")
        k = ask("Auswahl", validate=lambda x: None if x.lower() in ("n", "l", "m", "0", "?") or
                (x.isdigit() and 1 <= int(x) <= len(systems)) else "Ungültige Auswahl").lower()
        if k == "0":
            return
        if k == "?":
            print()
            for line in SYSTEMS_HELP:
                print(f"  {line}")
            pause()
        elif k == "n":
            _new_customer(ctx)
        elif k == "l":
            _new_lab(ctx)
        elif k == "m":
            master_menu(ctx)
        else:
            role, t = systems[int(k) - 1]
            if role == "Master":
                master_menu(ctx)
            elif role == "Kunde":
                customer_menu(ctx, next(c for c in ctx.cfg["customers"] if c["name"] == t["name"]))
            else:
                lab_system_menu(ctx, next(x for x in ctx.cfg["lab_systems"] if x["name"] == t["name"]))


def _new_customer(ctx):
    c = setup.edit_customer(ctx.cfg)
    ctx.save()
    print(green(f"Kunde {c['name']} angelegt."))
    from . import onboarding
    onboarding.forget(c["name"])
    if ask_yes("Jetzt vorbereiten und testen (Service-User, Paketquellen, Verbindung)?", True):
        if onboarding.onboard_target(ctx, c, "Kunde"):
            print(green(f"\nKunde {c['name']} ist eingerichtet und wird ab jetzt automatisch aktualisiert."))
    else:
        print(dim(f"  Später: Menü 2 → {c['name']} → 4 (Vorbereiten)."))
    pause()


def _new_lab(ctx):
    print(dim("  Ein Labor-System ist eine Test-VM wie beim Kunden (gleiches Betriebssystem, Checkmk-Site)."))
    print(dim("  Tipp: eine Kunden-VM in VirtualBox/VMware klonen, Hostname und IP ändern – siehe Hilfe „Labortest“."))
    t = setup.edit_lab(ctx.cfg)
    ctx.save()
    print(green(f"Labor-System {t['name']} angelegt."))
    from . import onboarding
    onboarding.forget(t["name"])
    if ask_yes("Jetzt vorbereiten und testen (Service-User, Repo 1 + 2, Verbindung)?", True):
        if onboarding.onboard_target(ctx, t, "Labor"):
            print(green(f"\nLabor-System {t['name']} ist eingerichtet. Neue Versionen werden ab jetzt dort getestet."))
    else:
        print(dim(f"  Später: Menü 2 → {t['name']} → 4 (Vorbereiten)."))
    pause()


# ================================================================ Einstellungen
SETTINGS_HELP = [
    "Repository & Spiegel – Repo von Hand aktualisieren, Betriebssysteme und Spiegel-Adressen, Checkmk-Pakete,",
    "                       ältere OS-Stände wieder veröffentlichen (Rückgriff)",
    "SSH & Tunnel         – Service-User und Schlüssel, Jumphost, Ports",
    "Benachrichtigungen   – Teams-Kanal, Checkmk-Services, welche Meldungen kommen",
    "Weboberfläche        – ein/aus, Benutzer, HTTPS",
    "Update-Server        – Pakete, nginx, Schlüssel, Zeitquelle einrichten bzw. prüfen",
    "Werkzeuge            – Edition wechseln, Labormodus (nur Testumgebung)",
]


def settings_menu(ctx):
    while True:
        k = menu("Einstellungen", [
            ("1", "Repository & Spiegel", "aktualisieren, Betriebssysteme, Checkmk-Pakete, ältere Stände"),
            ("2", "SSH & Tunnel", "Service-User, Schlüssel, Jumphost, Ports"),
            ("3", "Benachrichtigungen", "Teams, Checkmk-Services, Erinnerungen"),
            ("4", "Weboberfläche", "ein/aus, Benutzer, HTTPS"),
            ("5", "Update-Server", "einrichten und prüfen"),
            ("6", "Werkzeuge", "Edition wechseln, Labormodus"),
        ], help=SETTINGS_HELP)
        if k is None:
            return
        {"1": repo_menu, "2": ssh_menu, "3": notify_menu, "4": web_menu, "5": system_menu,
         "6": tools_menu}[k](ctx)


def tools_menu(ctx):
    while True:
        on = bool(ctx.cfg.get("lab", {}).get("enabled"))
        items = [("1", "Edition wechseln", f"aktuell {ctx.cfg['checkmk']['edition']} – z. B. auf eine gekaufte Edition"),
                 ("2", "Labormodus " + ("ausschalten" if on else "einschalten"),
                  "nur Testumgebung: Kunden-Systeme absichtlich auf alten Stand setzen")]
        if on:
            items.append(("3", red("Testsysteme zurücksetzen"), "Systeme, Checkmk-Version, OS-Pakete wählen"))
        k = menu("Werkzeuge", items, info=[f"Labormodus: {red('EINGESCHALTET') if on else 'aus'}"] +
                 ([dim("Nicht zu verwechseln mit dem Labortest (Menü f) – der braucht keinen Labormodus.")]))
        if k is None:
            return
        if k == "1":
            edition_dialog(ctx)
        elif k == "2":
            if not on and not ask_yes(red("Labormodus nur in einer TESTUMGEBUNG einschalten. Damit lassen sich "
                                          "Kunden-Sites zurücksetzen. Wirklich einschalten?"), False):
                continue
            ctx.cfg.setdefault("lab", {})["enabled"] = not on
            ctx.save()
            print(green("  Labormodus eingeschaltet – in der Weboberfläche erscheint jetzt 'Labor'.") if not on
                  else green("  Labormodus ausgeschaltet."))
            pause()
        elif k == "3" and on:
            lab_dialog(ctx)


# ================================================================ Freigaben
RELEASE_HELP = [
    "Repo 1 (Test)     – hier landet alles Neue aus dem täglichen Repo-Sync: neue Checkmk-Versionen und",
    "                    neue OS-Stände. Das bekommen nur Labor-Systeme und Systeme im Kanal „auch Ungetestetes“.",
    "Repo 2 (Freigabe) – das bekommen die Kunden im Wartungsfenster.",
    "Freigeben         – verschiebt eine Version bzw. einen Stand von Repo 1 nach Repo 2. Vorher werden",
    "                    Herstellersignatur und Prüfsumme (= getestete Datei) erneut geprüft.",
    "Labortest         – spielt das Neue auf den Labor-Systemen ein, genau wie im Wartungsfenster, und prüft",
    "                    danach technisch Dienste, Version und Weboberfläche. Läuft automatisch nach jedem",
    "                    Repo-Sync. Die neue Version bleibt im Labor installiert – für deine eigene Prüfung.",
    "Labor zurücksetzen – Labor-Site oder Betriebssystem auf einen älteren Stand, falls bei deinen Tests",
    "                    etwas kaputtgeht; fehlende Checkmk-Versionen werden dafür in Repo 1 bereitgestellt.",
    "Regeln            – bestimmen, was automatisch freigegeben wird (z. B. Betriebssysteme nach bestandenem",
    "                    Labortest + 1 Tag Wartezeit). Alles andere gibst du hier von Hand frei.",
    "Zurückziehen      – nimmt eine Freigabe zurück (Repo 2 wieder wie vorher). Installiertes bleibt installiert.",
    "OS-Upgrades (u)   – neue Major-Version des Betriebssystems (z. B. Ubuntu 24.04 → 26.04): Labortest auf einem",
    "                    Labor-System mit dem alten OS, deine Prüfung, Freigabe für ausgewählte Systeme, dann im",
    "                    Wartungsfenster nacheinander, der Master zuletzt. Nie automatisch freigegeben.",
]

OSUPGRADE_HELP = [
    "Gibt es für ein System eine neue Major-Version seines Betriebssystems, legt der Repo-Sync einen Upgrade-Weg an,",
    "spiegelt das neue OS nach Repo 1 und lädt die laufenden Checkmk-Versionen dafür.",
    "Labortest    – stellt EIN Labor-System mit dem alten OS um: Probelauf, Site sichern und stoppen, Checkmk-Paket",
    "               tauschen, Upgrade, Neustart, Prüfung. Läuft automatisch nach dem Repo-Sync (abschaltbar unter",
    "               f → 7). Das Labor bleibt danach auf dem neuen OS – für deine Prüfung.",
    "Freigeben    – immer von Hand: das neue OS kommt nach Repo 2, die ausgewählten Systeme (alle vorausgewählt)",
    "               werden fürs Wartungsfenster vorgemerkt. Weitere Systeme lassen sich später freigeben.",
    "Wartungsfenster – nach OS- und Checkmk-Updates, ein System nach dem anderen, Kunden zuerst, der Master zuletzt.",
    "               Nur, wenn noch genug Zeit bleibt (Standard 90 min). Beim ersten Fehler ist Schluss.",
    "Zurückziehen – nimmt noch nicht umgestellte Systeme wieder heraus. Ein OS-Upgrade lässt sich nicht",
    "               zurückdrehen – vorher Snapshot/Backup der VM.",
    "Wege: Ubuntu/Debian (apt), RHEL/Oracle/AlmaLinux/CentOS Stream (Leapp), openSUSE Leap (zypper dup).",
    "Rocky Linux und SLES 15 → 16 nur von Hand (kein Weg über den Tunnel).",
]


def os_upgrade_menu(ctx):
    from .osupgrade import OsUpgrade, overview
    while True:
        rows = overview(ctx.cfg)
        info = []
        if not rows:
            info.append(dim("Noch kein Upgrade-Weg – entsteht beim Repo-Sync, sobald es für ein System eine neue "
                            "Major-Version gibt."))
        for i, r in enumerate(rows, 1):
            col = {"test_ok": yellow, "test_fehler": red, "freigegeben": green}.get(r["status"], str)
            info.append(f"{bold(str(i))}) {r['from_label']} → {r['to_label']}   " + col(f"[{r['status_text']}]"))
            info.append(f"     {r['text']}")
            if r["systems"]:
                info.append(dim("     Systeme: " + ", ".join(f"{x['name']} ({x['text']})" for x in r["systems"])))
            info.append(dim(f"     Weg: {r['method']} · Labor mit dem alten OS: {', '.join(r['labs']) or 'keins'}"))
        k = menu("OS-Upgrades (neue Major-Version des Betriebssystems)", [
            ("1", "Labortest starten", "Upgrade auf einem Labor-System mit dem alten OS"),
            ("2", "Testergebnis eintragen", "deine Prüfung im Labor"),
            ("3", "Freigeben", "für ausgewählte Systeme (alle vorausgewählt)"),
            ("4", "Freigabe zurückziehen", "noch nicht umgestellte Systeme"),
            ("5", "Jetzt ausführen", "freigegebene Systeme sofort umstellen (statt im Wartungsfenster)"),
        ], info=info, help=OSUPGRADE_HELP)
        if k is None:
            return
        if k == "5":
            _os_upgrade_now(ctx)
            continue
        cand = [r for r in rows if r["status"] != "nicht_moeglich"]
        if not cand:
            print(dim("  Kein Upgrade-Weg, der sich automatisch umsetzen lässt."))
            pause()
            continue
        r = cand[0] if len(cand) == 1 else None
        if not r:
            n = ask("Welcher Upgrade-Weg? (Nummer, Enter = abbrechen)", "", required=False,
                    validate=lambda x: None if x.isdigit() and 1 <= int(x) <= len(rows)
                    and rows[int(x) - 1]["status"] != "nicht_moeglich" else "Nummer aus der Liste")
            if not n:
                continue
            r = rows[int(n) - 1]
        key, name = r["key"], f"{r['from_label']} → {r['to_label']}"
        if k == "1":
            if not r["labs"]:
                print(red(f"  Kein Labor-System mit {r['from_label']} – Menü 2 → l legt eins an."))
                pause()
                continue
            print(yellow(f"  {r['labs'][0]} wird auf {r['to_label']} umgestellt und bleibt danach so."))
            _run_logged(ctx, "labortest", lambda lg, rr, a, rp, u: OsUpgrade(u).labtest(key),
                        confirm=f"Labortest OS-Upgrade {name} jetzt starten?")
        elif k == "2":
            ok = ask_yes(f"{name}: hat deine Prüfung im Labor bestanden?", True)
            c = ask("Was hast du geprüft? (kurz)", validate=lambda x: None if x.strip() else "Bitte kurz beschreiben")
            _run_logged(ctx, "freigabe", lambda lg, rr, a, rp, u: OsUpgrade(u).set_test(key, ok, c))
        elif k == "3":
            _os_upgrade_release(ctx, r)
        elif k == "4":
            open_ = [x["name"] for x in r["systems"] if x["status"] == "freigegeben"]
            if not open_:
                print(dim("  Kein vorgemerktes System."))
                pause()
                continue
            raw = ask(f"Welche Systeme herausnehmen? (Komma, Enter = alle: {', '.join(open_)})", "", required=False)
            only = [x.strip() for x in raw.split(",") if x.strip()] or None
            _run_logged(ctx, "freigabe", lambda lg, rr, a, rp, u: OsUpgrade(u).revoke(key, only),
                        confirm=f"Freigabe für {', '.join(only or open_)} zurückziehen?")


def _os_upgrade_release(ctx, r):
    from .osupgrade import OsUpgrade
    cands = r["candidates"]
    name = f"{r['from_label']} → {r['to_label']}"
    header(f"Freigabe OS-Upgrade {name}")
    print(f"  {r['text']}")
    tested = r["status"] == "test_ok" or (r["status"] == "freigegeben" and (r.get("test") or {}).get("ok"))
    if not tested:
        print(yellow("  ! Kein bestandener Labortest" + (" – der letzte Test ist FEHLGESCHLAGEN." if
                                                         r["status"] == "test_fehler" else ".")))
    if not cands:
        print(dim(f"  Kein Kunde und kein Master läuft auf {r['from_label']}."))
    for i, n in enumerate(cands, 1):
        print(f"  [x] {bold(str(i))}) {n}")
    sel = list(cands)
    if cands:
        raw = ask("Enter = alle oben. Zum Abwählen Nummern angeben (z. B. 2,3)", "", required=False,
                  validate=lambda x: None if not x or all(p.strip().isdigit() and 1 <= int(p) <= len(cands)
                                                           for p in x.split(",")) else "Nummern aus der Liste")
        drop = {cands[int(p) - 1] for p in raw.split(",") if p.strip()}
        sel = [n for n in cands if n not in drop]
    print()
    print(f"  Freigegeben werden: {bold(', '.join(sel) or 'keine Systeme (nur das neue OS nach Repo 2)')}")
    print(dim("  Danach liegt das neue OS in Repo 2. Die Systeme werden im nächsten Wartungsfenster nacheinander"))
    print(dim("  umgestellt, der Master zuletzt. Ein OS-Upgrade lässt sich nicht zurückdrehen – vorher Snapshot!"))
    untested = False
    if not tested:
        untested = ask_yes("Trotzdem OHNE bestandenen Labortest freigeben?", False)
        if not untested:
            return
    c = ask("Kommentar (optional)", "", required=False)
    if not ask_yes("Freigeben?", True):
        return
    _run_logged(ctx, "freigabe", lambda lg, rr, a, rp, u: OsUpgrade(u).release(r["key"], sel, comment=c,
                                                                                allow_untested=untested))


def _os_upgrade_now(ctx):
    from .osupgrade import OsUpgrade
    log, remote, api, repo, upd = ctx.tools()
    log.echo = False
    todo = OsUpgrade(upd).pending()
    if not todo:
        print(dim("  Kein System ist für ein OS-Upgrade freigegeben (oder alle sind schon umgestellt)."))
        pause()
        return
    names = [t["name"] for t, _ in todo]
    raw = ask(f"Welche Systeme jetzt umstellen? (Komma, Enter = alle nacheinander: {', '.join(names)})", "",
              required=False)
    only = [x.strip() for x in raw.split(",") if x.strip()] or names
    if any(x not in names for x in only):
        print(red("  Nur freigegebene Systeme"))
        pause()
        return
    _run_logged(ctx, "os-upgrade", lambda lg, rr, a, rp, u: OsUpgrade(u).run_window(only, manual=True),
                confirm=f"OS-Upgrade jetzt für {', '.join(only)}? Die Sites sind dabei länger nicht erreichbar.")


def repo_lines(cfg, repo):
    """Repo 1 und Repo 2 untereinander, in Klartext (für Menü und 'releases')."""
    from .overview import repo_listing
    lst = repo_listing(cfg, repo)
    out = []

    def block(title, sub, entries, empty):
        out.append(bold(title) + dim(f" – {sub}"))
        if not entries:
            out.append(dim(f"    {empty}"))
        for e in entries:
            flag = yellow("  ⚠ liegt in beiden Repos – wird beim nächsten Lauf bereinigt") if e.get("both") else ""
            tag = yellow(" [Major]") if e.get("major") else ""
            out.append(f"    {e['name'][:28]:<28} {e['text']}{tag}{flag}")
            if e.get("note"):
                out.append(dim(f"    {'':<28} {e['note']}"))
        out.append("")
    block("REPO 1 · TEST", "neu, noch nicht freigegeben (bekommen nur Labor und Kanal „auch Ungetestetes“)",
          lst["repo1"], "leer – nichts Neues")
    block("REPO 2 · FREIGABE", "bekommen die Kunden im Wartungsfenster", lst["repo2"],
          "leer – noch nichts freigegeben")
    return out, lst


def releases_menu(ctx):
    from .release import rules_text
    while True:
        cfg = ctx.cfg
        repo = Repo(cfg, Log(echo=False))
        try:
            lines, lst = repo_lines(cfg, repo)
        except Exception as e:
            lines, lst = [red(f"Repos nicht lesbar: {e}")], {"repo1": [], "repo2": []}
        labs = [t["name"] for t in cfg.get("lab_systems", []) if t.get("enabled", True)]
        lines += [dim("Regeln: " + rules_text(cfg)),
                  dim("Labor-Systeme: " + (", ".join(labs) if labs else "keins – Menü 2 → l legt eins an"))]
        from .osupgrade import overview as _upg
        for r in _upg(cfg):
            if r["status"] in ("test_ok", "test_fehler", "im_test", "neu", "freigegeben"):
                col = {"test_ok": yellow, "test_fehler": red}.get(r["status"], dim)
                lines.append(col(f"OS-Upgrade {r['from_label']} → {r['to_label']}: {r['status_text']} → u"))
        k = menu("Freigaben: Repo 1 (Test) → Repo 2 (Freigabe)", [
            ("1", "Freigeben", "Repo 1 → Repo 2"),
            ("2", "Labortest starten", "Neues auf den Labor-Systemen testen"),
            ("3", "Testergebnis eintragen", "selbst getestet (ohne Labor-System)"),
            ("4", "Freigabe zurückziehen", "Repo 2 wieder wie vorher"),
            ("r", "Labor zurücksetzen", "Checkmk-Site oder Betriebssystem, Version bereitstellen"),
            (None, ""),
            ("5", "Regeln", "was automatisch freigegeben wird"),
            ("6", "Aufbewahrung", "wie viele Stände je Repo bleiben"),
            ("7", "Labortest-Einstellungen", "automatisch, Ausgangsstand, Rollback, Prüfungen"),
            ("8", "Ältere Stände und Verlauf", "alles, auch Ersetztes und Archiviertes"),
            ("u", "OS-Upgrades", "neue Major-Version des Betriebssystems: Labortest, Freigabe je System"),
            ("x", "Export / Import", "Archiv mit signiertem Manifest"),
        ], info=lines, help=RELEASE_HELP)
        if k is None:
            return
        if k == "1":
            _release_dialog(ctx, lst["repo1"])
        elif k == "2":
            labtest_dialog(ctx)
        elif k == "3":
            _test_result_dialog(ctx, lst["repo1"])
        elif k == "4":
            _revoke_dialog(ctx, lst["repo2"])
        elif k == "r":
            lab_reset_dialog(ctx)
        elif k == "5":
            _edit_release_rules(ctx)
        elif k == "6":
            _edit_retention(ctx)
        elif k == "7":
            _edit_labtest(ctx)
        elif k == "8":
            from .cli import print_history
            print_history(cfg)
            pause()
        elif k == "u":
            os_upgrade_menu(ctx)
        elif k == "x":
            archive_dialog(ctx)


def _pick(entries, title, empty="Nichts vorhanden."):
    if not entries:
        print(dim(f"  {empty}"))
        pause()
        return None
    header(title)
    for i, e in enumerate(entries, 1):
        print(f"  {bold(str(i))}) {e['name']:<28} {e['text']}")
    n = ask("Nummer (Enter = abbrechen)", "", required=False,
            validate=lambda x: None if x.isdigit() and 1 <= int(x) <= len(entries) else "Nummer aus der Liste")
    return entries[int(n) - 1] if n else None


def _release_dialog(ctx, repo1):
    from .release import Releases
    from .release import OPEN
    e = _pick([x for x in repo1 if x.get("status") in OPEN], "Was soll freigegeben werden? (Repo 1 → Repo 2)",
              "Nichts freizugeben – Repo 1 ist leer. Neues kommt mit dem nächsten Repo-Sync "
              "(täglich oder: Menü 5 → 1 → 1).")
    if not e:
        return
    tested = e.get("status") == "test_ok"
    print()
    print(f"  {bold(e['name'])}: {e['text']}")
    print("  Danach liegt es in Repo 2 und kommt im nächsten Wartungsfenster zu den Kunden (Kanal „nur Freigegebenes“).")
    if e["kind"] == "checkmk":
        print(dim("  Vorher werden Signatur von Checkmk und Prüfsumme (= getestete Datei) erneut geprüft."))
    if not tested:
        print(yellow("  ! Kein bestandener Labortest" + (" – der letzte Test ist FEHLGESCHLAGEN." if
                                                         e.get("status") == "test_fehler" else ".")))
        if not ask_yes("  Trotzdem bewusst ohne Test freigeben?", False):
            return
    note = ask("Kommentar (steht im signierten Freigabe-Protokoll)" + ("" if tested else ", z. B. was du geprüft hast"),
               "" if tested else None, required=not tested)
    if e["kind"] == "checkmk":
        _run_logged(ctx, "freigabe", lambda lg, r, a, rp, u: Releases(rp).release_checkmk(
            e["edition"], e["version"], comment=note, allow_untested=not tested))
    else:
        _run_logged(ctx, "freigabe", lambda lg, r, a, rp, u: Releases(rp).release_os(
            e["profile"], e["snapshot"], comment=note, allow_untested=not tested))


def _test_result_dialog(ctx, repo1):
    from .release import Releases, cmk_key
    from .release import OPEN
    e = _pick([x for x in repo1 if x.get("status") in OPEN], "Wofür ein Testergebnis eintragen?",
              "Nichts zu testen – Repo 1 ist leer.")
    if not e:
        return
    good = ask_yes("Test bestanden?", True)
    note = ask("Was wurde getestet?", "")
    rel = Releases(Repo(ctx.cfg, Log(echo=False)))
    if e["kind"] == "checkmk":
        rel.set_test("checkmk", cmk_key(e["edition"], e["version"]), good, comment=note)
    else:
        rel.set_test(e["profile"], e["snapshot"], good, comment=note)
    print(green("  Eingetragen.") + dim("  Was jetzt passiert, steht in der Liste (Menü f)."))
    pause()


def _revoke_dialog(ctx, repo2):
    from .release import Releases
    cands = [e for e in repo2 if e["kind"] == "checkmk" or e.get("snapshot")]
    e = _pick(cands, "Welche Freigabe zurückziehen?", "Repo 2 ist leer – nichts zurückzuziehen.")
    if not e:
        return
    if e["kind"] == "checkmk":
        print("  Die Version verschwindet aus Repo 2. Systeme, die sie schon haben, behalten sie (kein Downgrade).")
    else:
        print("  Repo 2 geht für dieses Betriebssystem auf den vorherigen freigegebenen Stand zurück.")
    note = ask("Grund", None)
    if e["kind"] == "checkmk":
        _run_logged(ctx, "freigabe", lambda lg, r, a, rp, u: Releases(rp).revoke_checkmk(
            e["edition"], e["version"], comment=note), "Jetzt zurückziehen?")
    else:
        _run_logged(ctx, "freigabe", lambda lg, r, a, rp, u: Releases(rp).revoke_os(e["profile"], comment=note),
                    "Jetzt zurückziehen?")


def _edit_release_rules(ctx):
    from .release import PRESETS, apply_preset, current_preset, rules_text
    cfg = ctx.cfg
    header("Regeln: was automatisch von Repo 1 nach Repo 2 geht")
    print(f"  Jetzt: {rules_text(cfg)}")
    print(dim("  Wartezeit: Hersteller ziehen fehlerhafte Updates oft innerhalb von 1–2 Tagen zurück; außerdem"))
    print(dim("  kannst du in dieser Zeit noch eingreifen (Testergebnis „fehlgeschlagen“ eintragen)."))
    print()
    opts = [(k, f"{t} – {d}") for k, (t, d, _) in PRESETS.items()] + [("eigen", "Eigene Einstellung – jede Regel einzeln")]
    choice = ask_choice("Auswahl", opts, current_preset(cfg) or "eigen")
    if choice != "eigen":
        apply_preset(cfg, choice)
    else:
        r = cfg["release"]
        print(dim("  manuell    = nur von Hand (Menü f, Weboberfläche oder Befehl release)"))
        print(dim("  nach_test  = automatisch, sobald der Labortest bestanden ist (plus Wartezeit)"))
        print(dim("  ungetestet = automatisch ohne Test (plus Wartezeit)"))
        _ask_policy("Checkmk", r["checkmk"], False)
        r["major_manual"] = ask_yes("Neue Checkmk-Major-Versionen immer nur von Hand freigeben (empfohlen)?",
                                    r.get("major_manual", True))
        _ask_policy("Betriebssysteme (Standard)", r["os"], True)
        profs = list(cfg["os_profiles"])
        if profs and ask_yes("Für einzelne Betriebssysteme abweichende Regeln festlegen?", False):
            for pid in profs:
                cur = r.setdefault("os_profile", {}).get(pid)
                if ask_yes(f"  {pid}: eigene Regel" + (" (bisher: " + cur.get("mode", "") + ")" if cur else "") + "?",
                           bool(cur)):
                    r["os_profile"][pid] = _ask_policy(pid, dict(cur or r["os"]), True)
                else:
                    r["os_profile"].pop(pid, None)
    ctx.save()
    print(green(f"  Gespeichert. {rules_text(cfg)}"))
    pause()
