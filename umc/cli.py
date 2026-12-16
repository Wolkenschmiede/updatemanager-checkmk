"""Kommandozeile: updatemanager-checkmk [Befehl] [Optionen]."""
import os
import re
import sys

from . import VERSION, config, setup
from .common import Log, bold, dim, red, run_lock, vbase
from .logo import banner
from .menu import Ctx, main_menu, repo_sync, status_view
from .ui import Abort

USAGE = """Aufruf: updatemanager-checkmk [Befehl] [Optionen]

Ohne Befehl startet das Menü (beim ersten Start der Einrichtungsassistent).

Erste Einrichtung (alles in einem Durchgang):
  updatemanager-checkmk  ->  Assistent fragt Einstellungen ab und erledigt danach der Reihe nach:
  Update-Server einrichten, REST-API prüfen, Master und Kunden vorbereiten (Admin-Login der VMs),
  Repo synchronisieren, Verbindung testen, Zeitplan aktivieren. Was übersprungen wurde, steht im
  Hauptmenü unter 'e' (Checkliste) und lässt sich dort nachholen.

Später erweitern:
  Neuer Kunde     Menü 2 -> n   (anlegen, vorbereiten, testen – in einem Durchgang)
  Labor-System    Menü 2 -> l   (Test-VM für den Labortest)
  Master ändern   Menü 2 -> Master -> 1   (danach -> 4 vorbereiten, falls neue VM)
  Was fehlt noch? updatemanager-checkmk checklist   bzw. Menü e

Befehle:
  status                 Status-Übersicht
  check                  Vorprüfung aller Systeme (SSH, sudo, Zeit, Tunnel, Platz)
  repo-sync              Checkmk-Versionen prüfen/laden + Ubuntu-Repo synchronisieren
  inventory              Systeme erfassen: OS, Version, offene Updates, Checkmk, Paketlisten
  refresh                Aktualisieren: Vorprüfung + Systeme erfassen (wie Hauptmenü a)
  update-os              OS-Updates (Kunden, danach Master)
  update-checkmk         Checkmk-Updates (Remote Sites, danach Master)
  maintenance            Wartungslauf (läuft nur im Wartungsfenster, außer mit --force)
  prepare NAME           Vorbereitungs-Skript für Kunde/Master NAME erzeugen
  edition-switch EDITION alle Sites auf eine höhere Edition umstellen (gleiche Version)
  checkmk-check          beim Hersteller nach neuen Checkmk-Versionen suchen und laden
  checkmk-fetch VERSION  bestimmte Checkmk-Version für alle Betriebssysteme ins Repo laden
  checkmk-import DATEI   Checkmk-Paket von Hand aufnehmen (nur mit gültiger Signatur; --profile ID);
                         --repo freigabe: selbst getestet -> direkt in Repo 2 (--kommentar TEXT)
  verify-repo            Herstellersignaturen aller Pakete im Repo prüfen (Checkmk + rpm-Spiegel)
  vendor-keys            Herstellerschlüssel der rpm-Spiegel anzeigen; 'vendor-keys import PROFIL QUELLE'
                         (https-Adresse oder Datei), 'vendor-keys reset PROFIL' (beim nächsten Sync neu laden)
  checkmk-list           Checkmk-Pakete im Repo mit Nutzung anzeigen
  checkmk-delete VERSION Checkmk-Paket aus dem Repo löschen (--profile ID, --edition NAME)
  checkmk-cleanup        Checkmk-Pakete löschen, die keine Site mehr braucht
  repo-cleanup           alte Repo-Stände (OS-Spiegel) aufräumen
  repo-rollback ID STAND älteren Repo-Stand eines Betriebssystems veröffentlichen
  lab-systems            Labor-Systeme mit Betriebssystem und Checkmk-Version anzeigen (anlegen: Menü 2 -> l)
  labtest                alle offenen Stände im Labor testen (wie nach dem Repo-Sync)
  labtest checkmk VERSION        bestimmte Checkmk-Version im Labor testen – ab dem im Labor installierten
                                 Stand (--produktiv: vorher auf den Produktivstand zurücksetzen)
  labtest os PROFIL [STAND]      OS-Stand im Labor testen (Standard: aktueller Stand in Repo 1)
  lab-reset [vorher|produktiv|VERSION]  Labor-Site zurücksetzen (Standard: vorher = Stand vor dem letzten
                                 Labortest; --only NAME für ein Labor-System). Liegt VERSION in keinem Repo,
                                 wird sie beim Hersteller geladen und für den Rollback bereitgestellt
  lab-reset-os [produktiv|STAND] Betriebssystem der Labor-Systeme auf einen älteren Stand derselben Major-Version
                                 (auch Downgrades; ältere Major-Version nur per Snapshot der VM)
  provide checkmk VERSION        Checkmk-Version für einen Rollback in Repo 1 laden (kein Release-Kandidat,
                                 Signatur geprüft; --profile ID für ein Betriebssystem)
  os-majors              Systeme, für die es eine neue OS-Major-Version gibt
  os-upgrade             OS-Upgrade-Wege (neue Major-Version, z. B. Ubuntu 24.04 -> 26.04) und ihr Stand
  os-upgrade labtest WEG         Upgrade auf EINEM Labor-System mit dem alten OS testen (bleibt danach neu)
  os-upgrade test-result WEG ok|fehler --kommentar TEXT   eigenes Testergebnis eintragen
  os-upgrade release WEG         freigeben – ohne --only für alle Systeme mit dem alten OS (--ohne-test,
                                 --kommentar TEXT, --keine: nur das Ziel-OS nach Repo 2, noch kein System)
  os-upgrade revoke WEG          noch nicht umgestellte Systeme zurückziehen (--only NAME,...)
  os-upgrade run                 freigegebene Systeme jetzt umstellen statt im Wartungsfenster (--only NAME)
                                 WEG = Quell-Profil (z. B. ubuntu-noble) oder quelle>ziel
  lab on|off|status      Labormodus (nur Testumgebung): Systeme auf alten Stand zurücksetzen
  lab-versions           ältere Checkmk-Versionen des aktuellen Zweigs anzeigen
  lab-rollback           Testsysteme zurücksetzen: --checkmk VERSION, --os, --clear-repo, --only NAME
  web on|off|status      Weboberfläche ein-/ausschalten (siehe Hilfe)
  web passwd [BENUTZER]  Benutzer für die Weboberfläche anlegen / Passwort ändern
  web tls                Zertifikat für HTTPS erzeugen
  setup                  Einrichtungsassistent erneut starten (danach offene Schritte erledigen)
  checklist              Einrichtungs-Checkliste anzeigen (Rückgabewert 0 = alles erledigt)
  notify-test            Testnachricht an den Teams-Kanal senden
  checkmk-localcheck     Status als Checkmk-Local-Check ausgeben (für den Agenten)

Repo 1 (Test) und Repo 2 (Freigabe):
  todo                   Was wartet auf dich? (Freigaben, Fehler, offene Einrichtung) + nächstes Wartungsfenster
  releases               Inhalt von Repo 1 (Test) und Repo 2 (Freigabe); --alle: auch ältere Stände, Verlauf
  release checkmk VERSION        Checkmk-Version freigeben (--ohne-test, --kommentar TEXT, --edition NAME)
  release os PROFIL [STAND]      OS-Stand freigeben (Standard: aktueller Stand in Repo 1)
  revoke checkmk VERSION         Freigabe zurückziehen (Version verschwindet aus Repo 2)
  revoke os PROFIL               Repo 2 auf den vorherigen freigegebenen Stand zurücksetzen
  test-result checkmk VERSION ok|fehler      Testergebnis von Hand eintragen (--kommentar TEXT)
  test-result os PROFIL STAND ok|fehler
  auto-release           automatische Freigaben jetzt prüfen (läuft sonst mit Repo-Sync und Wartungslauf)

Export und Import (Archiv mit signiertem Manifest):
  repo-export            Repo 2 (Freigabe) als Archiv nach <repo>/export/ (--repo test, --profile ID, --nur-checkmk,
                         --format tar|tar.gz; Standard tar.gz). Die letzten 5 Exporte bleiben.
  repo-import DATEI      Archiv prüfen und übernehmen: Signatur des Manifests, Prüfsummen, Herstellersignaturen;
                         Ziel Repo 1 (--repo freigabe: direkt freigeben). --schluessel FINGERABDRUCK: Export
                         eines anderen Update-Servers (Fingerabdruck vorher abgleichen)

Optionen:
  --only NAME[,NAME]     nur diese Kunden (bzw. den Master per Namen)
  --no-master            Master auslassen
  --dry-run              Testmodus: zeigt, was passieren würde, ändert nichts
  --force                maintenance auch außerhalb des Wartungsfensters
  -h                     diese Kurzhilfe
  --help                 ausführliche Hilfe (docs/HILFE.md)
  --version              Version anzeigen
"""


def show_help():
    from .helpview import HELP_FILE, show_all
    if HELP_FILE.exists():
        show_all()
    else:
        print(USAGE)


def _opt(args, name):
    if name in args:
        i = args.index(name)
        if i + 1 < len(args):
            val = args[i + 1]
            del args[i:i + 2]
            return val
        del args[i]
    return None


def _lab_cli(cfg, args):
    sub = args[0] if args else "status"
    if sub in ("on", "off"):
        cfg.setdefault("lab", {})["enabled"] = sub == "on"
        config.save(cfg)
        if sub == "on":
            print(red("Labormodus EINGESCHALTET – nur für Testumgebungen! Damit lassen sich Sites und Pakete "
                      "auf alte Stände zurücksetzen."))
        else:
            print("Labormodus ausgeschaltet.")
        return 0
    print(f"Labormodus: {'an' if cfg.get('lab', {}).get('enabled') else 'aus'}   (updatemanager-checkmk lab on|off)")
    return 0


def _lab_rollback(cfg, upd, only, version, flags):
    from .lab import Lab, enabled
    if not enabled(cfg):
        print(red("Labormodus ist aus. Einschalten (nur Testumgebung!): updatemanager-checkmk lab on"))
        return False
    if not version and not flags["--os"] and not flags["--clear-repo"]:
        print(red("Bitte angeben, was zurückgesetzt wird: --checkmk VERSION und/oder --os (und optional --clear-repo)"))
        return False
    return Lab(upd).rollback(only, version, flags["--os"], flags["--clear-repo"])


def _vendor_keys(cfg, args):
    from . import rpmsig
    sub = args[0] if args else "list"
    if sub == "list":
        profs = [p for p in cfg["os_profiles"].values() if p["family"] != "apt"]
        if not profs:
            print("Keine rpm-Betriebssysteme (RHEL-Familie, SUSE) erfasst.")
        for p in profs:
            print(f"{p['id']}:")
            for src in p.get("gpg_keys", []) or ["(keine Adresse hinterlegt)"]:
                print(f"  Quelle      {src}")
            fprs = rpmsig.pinned(p["id"])
            for f in fprs:
                print(f"  Schlüssel  {f}")
            if not fprs:
                print("  Schlüssel  noch nicht geladen (passiert beim nächsten Repo-Sync)")
        return 0
    if sub in ("import", "reset"):
        if len(args) < (3 if sub == "import" else 2):
            print(red("Aufruf: updatemanager-checkmk vendor-keys import PROFIL QUELLE | reset PROFIL"))
            return 2
        p = cfg["os_profiles"].get(args[1])
        if not p or p["family"] == "apt":
            print(red(f"Unbekanntes rpm-Profil: {args[1]}"))
            return 2
        if sub == "reset":
            rpmsig.reset_keys(p["id"])
            print(f"{p['id']}: Schlüssel entfernt – werden beim nächsten Repo-Sync neu geladen und festgehalten.")
            return 0
        try:
            keys = rpmsig.split_keys(rpmsig._load_source(args[2]))
        except Exception as e:
            print(red(f"Schlüssel nicht lesbar: {e}"))
            return 1
        for fpr in keys:
            print(f"  Fingerabdruck {fpr}")
        if interactive_yes("Diese(n) Schlüssel als Herstellerschlüssel für " + p["id"] + " aufnehmen?"):
            rpmsig.store_keys(p["id"], keys, args[2], Log(), allow_new=True)
            print("Aufgenommen.")
            return 0
        print("Nicht aufgenommen.")
        return 1
    print(red("Aufruf: updatemanager-checkmk vendor-keys [list | import PROFIL QUELLE | reset PROFIL]"))
    return 2


def interactive_yes(question):
    if not sys.stdin.isatty():
        print(red("Nur interaktiv möglich (Fingerabdruck bestätigen)."))
        return False
    from .ui import ask_yes
    return ask_yes(question, False)


def print_releases(cfg):
    """Inhalt von Repo 1 (Test) und Repo 2 (Freigabe) untereinander, in Klartext."""
    from .common import Log as _Log
    from .menu import repo_lines
    from .release import rules_text
    from .repo import Repo
    lines, _ = repo_lines(cfg, Repo(cfg, _Log(echo=False)))
    print("\n".join(lines))
    print("Regeln: " + rules_text(cfg))
    print("Freigeben: Menü f, Weboberfläche -> Freigaben oder 'updatemanager-checkmk release checkmk VERSION'")
    print("Alles mit Verlauf: updatemanager-checkmk releases --alle")
    return 0


def print_history(cfg):
    """Alle Stände (auch ersetzte und archivierte) mit Status – für die Nachverfolgung."""
    from .common import Log as _Log
    from .release import Releases, MODES, fmt_snapshot, short_status, summary_text
    from .repo import Repo
    rel = Releases(Repo(cfg, _Log(echo=False)))
    ov = rel.overview()
    from .overview import snapshots_now
    now_snaps = snapshots_now(cfg, rel.repo)
    pol = ov["policy"]
    c = pol["checkmk"]
    print(f"Checkmk – Regel: {MODES.get(c['mode'], c['mode'])}, Wartezeit {c.get('wait_days', 0)} Tag(e)"
          + ("" if c.get("lab") else " (kein Labor-System mit Site)"))
    rows = [e for e in ov["checkmk"] if e["status"] != "geloescht"]
    if not rows:
        print("  keine Checkmk-Versionen")
    for e in rows:
        where = "Repo 2" if e["status"] == "freigegeben" else "Repo 1" if e.get("status") in (
            "neu", "im_test", "test_ok", "test_fehler") and e.get("in_test", True) is not False else "–"
        print(f"  {e['version']:<12} {e['edition']:<10} {where:<7} {short_status(e)}"
              + ("  [Major]" if e.get("major") else ""))
    for pid, lst in ov["os"].items():
        pp = pol.get(pid, {})
        cur = now_snaps.get(pid, {})
        print(f"\n{pid} – Regel: {MODES.get(pp.get('mode'), pp.get('mode'))}, Wartezeit {pp.get('wait_days', 0)} "
              f"Tag(e)" + ("" if pp.get("lab") else f", ohne Labor-System: {pp.get('ohne_labor')}"))
        print(f"  Repo 1: {fmt_snapshot(cur.get('test')) if cur.get('test') else 'leer'}   "
              f"Repo 2: {fmt_snapshot(cur.get('freigabe')) if cur.get('freigabe') else 'noch kein Stand'}")
        for e in [e for e in lst if e.get("status") != "geloescht"][:15]:
            mark = ("R2" if e["snapshot"] == cur.get("freigabe") else "  ") + \
                (" R1" if e["snapshot"] == cur.get("test") else "   ")
            print(f"  {mark} {fmt_snapshot(e['snapshot']):<17} {short_status(e)}  {summary_text(e)}")
    print("\nR1 / R2 = aktuell in Repo 1 bzw. Repo 2")
    return 0


def _release_cmd(cfg, rp, args, flags, comment, ed_opt, revoke=False):
    from .release import Releases
    rel = Releases(rp)
    rel.migrate()
    if len(args) < 3 and not (len(args) == 2 and args[1] == "os"):
        print(red("Aufruf: updatemanager-checkmk " + ("revoke" if revoke else "release") + " checkmk VERSION | os PROFIL"
                  + ("" if revoke else " [STAND]")))
        return False
    what = args[1]
    if what == "checkmk":
        ed = ed_opt or cfg["checkmk"]["edition"]
        if revoke:
            return rel.revoke_checkmk(ed, args[2], comment=comment)
        return rel.release_checkmk(ed, args[2], comment=comment, allow_untested=flags["--ohne-test"])
    if what == "os" and len(args) >= 3:
        if revoke:
            return rel.revoke_os(args[2], comment=comment)
        return rel.release_os(args[2], args[3] if len(args) > 3 else None, comment=comment,
                              allow_untested=flags["--ohne-test"])
    print(red("Erwartet: checkmk VERSION oder os PROFIL"))
    return False


def _test_result(cfg, rp, args, comment, ed_opt):
    from .release import Releases, cmk_key
    rel = Releases(rp)
    if len(args) >= 4 and args[1] == "checkmk" and args[3] in ("ok", "fehler"):
        key = cmk_key(ed_opt or cfg["checkmk"]["edition"], args[2])
        ok = rel.set_test("checkmk", key, args[3] == "ok", comment=comment or "manuell getestet")
    elif len(args) >= 5 and args[1] == "os" and args[4] in ("ok", "fehler"):
        ok = rel.set_test(args[2], args[3], args[4] == "ok", comment=comment or "manuell getestet")
    else:
        print(red("Aufruf: updatemanager-checkmk test-result checkmk VERSION ok|fehler | os PROFIL STAND ok|fehler"))
        return False
    if not ok:
        print(red("Unbekannte Version bzw. unbekannter Stand"))
    else:
        rp.log.ok("Testergebnis eingetragen")
    return ok


def _auto_release(rp):
    from .release import Releases
    rel = Releases(rp)
    rel.migrate()
    rel.auto_release()
    return True


def _cleanup(rp):
    from .release import Releases
    return Releases(rp).cleanup_all() >= 0


def _labtest(upd, args, flags):
    from .labtest import LabTest
    lt = LabTest(upd)
    if len(args) == 1:
        return lt.run_open(notify=True)
    if len(args) >= 3 and args[1] == "checkmk":
        r = lt.checkmk(args[2], start="produktiv" if flags["--produktiv"] else
                       "labor" if flags["--ohne-reset"] else None)
    elif len(args) >= 3 and args[1] == "os":
        r = lt.os(args[2], args[3] if len(args) > 3 else None)
    else:
        print(red("Aufruf: updatemanager-checkmk labtest [checkmk VERSION | os PROFIL [STAND]]"))
        return False
    upd.summary("Labortest", {t: (st, "bestanden" if st else "fehlgeschlagen" if st is False else "nicht getestet")
                              for t, st in lt.done})
    return r is not False and r is not None


def _lab_reset(upd, args, only):
    from .labtest import LabTest
    target = args[1] if len(args) > 1 else "vorher"
    if target not in ("vorher", "produktiv") and not re.match(r"^\d+\.\d+\.\d+(?:p\d+)?$", target):
        print(red("Aufruf: updatemanager-checkmk lab-reset [vorher|produktiv|VERSION] [--only NAME]"))
        return False
    return LabTest(upd).reset(only, target) is True


def _lab_reset_os(upd, args, only):
    from .labtest import LabTest
    target = args[1] if len(args) > 1 else "produktiv"
    if target != "produktiv" and not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$", target):
        print(red("Aufruf: updatemanager-checkmk lab-reset-os [produktiv|STAND] [--only NAME]"))
        return False
    return LabTest(upd).reset_os(only, target) is not False


def _provide(cfg, rp, args, prof_opt, comment):
    from .release import Releases
    if len(args) < 3 or args[1] != "checkmk" or not re.match(r"^\d+\.\d+\.\d+(?:p\d+)?$", args[2]):
        print(red("Aufruf: updatemanager-checkmk provide checkmk VERSION [--profile ID]"))
        return False
    profs = None
    if prof_opt:
        p = cfg["os_profiles"].get(prof_opt)
        if not p:
            print(red(f"Unbekanntes Profil: {prof_opt}"))
            return False
        profs = [p]
    return Releases(rp).provide_checkmk(args[2], profs, comment=comment)


def print_todo(cfg):
    """Was auf dich wartet und wann das nächste Wartungsfenster ist (Rückgabewert 1 bei Fehlern)."""
    from .overview import next_run_text, todo
    items = todo(cfg)
    if not items:
        print("Nichts wartet auf dich.")
    for it in items:
        sym = {"bad": "FEHLER ", "warn": "TODO   ", "info": "INFO   "}[it["level"]]
        print(f"{sym}{it['text']}" + (f"\n       {it['hint']}" if it.get("hint") else ""))
    print(f"Nächstes Wartungsfenster: {next_run_text(cfg)}")
    return 1 if any(i["level"] == "bad" for i in items) else 0


def print_lab_systems(cfg):
    from .labtest import last_tests, overview
    rows = overview(cfg)
    if not rows:
        print("Keine Labor-Systeme. Anlegen: Menü 2 -> l (oder Weboberfläche -> Systeme).")
    for r in rows:
        print(f"{r['name']:<18} {r['host']:<18} Site {r['site'] or '–':<10} {r['label'] or 'noch nicht erfasst':<28} "
              f"Checkmk {r['checkmk'] or '–'}" + ("" if r["enabled"] else "  (deaktiviert)"))
    tests = last_tests(8, cfg)
    if tests:
        print("\nLetzte Labortests:")
    for t in tests:
        print(f"  {t.get('time', '')[:16].replace('T', ' ')}  {'OK    ' if t.get('ok') else 'FEHLER'}  {t['what']}")
    return 0


def print_os_majors(cfg):
    from .common import load_state
    from .notify import os_major_check
    found = os_major_check(cfg, Log(echo=False), dry_run=True)
    if not found:
        print("Alle Kunden und der Master laufen auf der neuesten OS-Major-Version (laut Tabelle; "
              "anpassbar über notify.os_latest).")
    for n, f in sorted(found.items()):
        print(f"{n:<20} {f['label']:<32} -> {f['os_id']} {f['latest']}")
    st = (load_state().get("os_majors") or {}).get("time")
    if st:
        print(f"\nZuletzt beim Repo-Sync geprüft: {st[:16].replace('T', ' ')}")
    return 0


def print_os_upgrades(cfg):
    from .osupgrade import overview
    rows = overview(cfg)
    if not rows:
        print("Kein OS-Upgrade-Weg – entsteht beim Repo-Sync, sobald es für ein System eine neue Major-Version gibt.")
        return 0
    for r in rows:
        print(bold(f"{r['from_label']} → {r['to_label']}") + f"   [{r['status_text']}]   Weg: {r['method']}")
        print(f"  {r['text']}")
        print(dim(f"  WEG: {r['key']}   Labor: {', '.join(r['labs']) or 'keins mit diesem OS'}"))
        for x in r["systems"]:
            print(dim(f"    {x['name']:<20} {x['text']}" + (f" – {x['msg'][:80]}" if x.get("msg") else "")))
    return 0


def _os_upgrade_cmd(cfg, u, args, only, flags, comment):
    from .osupgrade import OsUpgrade, find
    sub = args[1] if len(args) > 1 else ""
    osu = OsUpgrade(u)
    if sub == "run":
        return osu.run_window(only, manual=True)
    if sub not in ("labtest", "test-result", "release", "revoke") or len(args) < 3:
        print(red("Aufruf: updatemanager-checkmk os-upgrade labtest|test-result|release|revoke WEG … (siehe -h)"))
        return False
    e = find(args[2])
    if not e:
        print(red(f"Unbekannter Upgrade-Weg: {args[2]} – 'updatemanager-checkmk os-upgrade' zeigt alle"))
        return False
    if sub == "labtest":
        return osu.labtest(e["key"]) is True
    if sub == "test-result":
        if len(args) < 4 or args[3] not in ("ok", "fehler") or not comment:
            print(red("Aufruf: os-upgrade test-result WEG ok|fehler --kommentar TEXT"))
            return False
        return osu.set_test(e["key"], args[3] == "ok", comment)
    if sub == "release":
        systems = [] if flags["--keine"] else only
        return osu.release(e["key"], systems, comment=comment, allow_untested=flags["--ohne-test"])
    return osu.revoke(e["key"], only, comment=comment)


def _export(rp, kind, profile, only_checkmk, fmt):
    from .archive import Exporter
    try:
        return Exporter(rp).export(kind, profile, only_checkmk, fmt) is not None
    except ValueError as e:
        print(red(str(e)))
        return False


def _import(rp, path, kind, trust, comment):
    from .archive import Importer
    return Importer(rp).run(path, kind, trust, comment)


def _need(args, n, usage):
    if len(args) <= n:
        print(red(f"Aufruf: updatemanager-checkmk {usage}"))
        return False
    return True


def _checkmk_check(cfg, upd, api, repo):
    from .menu import master_version
    from .notify import announce_new
    repo.check_checkmk(master_version(cfg, api, upd))
    announce_new(cfg, repo.log, repo, repo.dry)
    return True


def _checkmk_delete(cfg, repo, ver, profile=None, edition=None):
    edition = edition or cfg["checkmk"]["edition"]
    profs = [repo.profile(profile)] if profile else list(cfg["os_profiles"].values())
    if profile and not profs[0]:
        print(red(f"Unbekanntes Betriebssystem-Profil: {profile}"))
        return False
    hits = [p for p in profs if any(d["version"] == ver and d["edition"] == edition for d in repo.checkmk_files(p))]
    if not hits:
        print(red(f"check-mk-{edition}-{ver} ist nicht im Repo"))
        return False
    return all(repo.delete_checkmk(p, edition, ver) for p in hits)


def _rollback(repo, pid, snap):
    """Freigabe-Repo auf einen früher freigegebenen Stand setzen (ungetestete Stände: 'release os')."""
    from .release import data
    p = repo.profile(pid)
    if not p or snap not in repo.snapshots(p, "test") + repo.snapshots(p, "freigabe"):
        print(red(f"Unbekanntes Profil oder unbekannter Stand: {pid} {snap}"))
        return False
    e = data()["os"].get(pid, {}).get(snap) or {}
    if not (e.get("release") or e.get("status") in ("freigegeben", "zurueckgezogen", "archiviert")):
        print(red(f"{snap} war nie freigegeben – dafür 'updatemanager-checkmk release os {pid} {snap}' verwenden"))
        return False
    return repo.rollback(p, snap)


def main(argv):
    args = list(argv)
    if any(a in ("--help", "help") for a in args):
        show_help()
        return 0
    if "-h" in args:
        print(USAGE)
        return 0
    if "--version" in args:
        print(f"updatemanager-checkmk {VERSION}")
        return 0
    flags = {f: f in args for f in ("--dry-run", "--force", "--no-master", "--os", "--clear-repo", "--ohne-test",
                                     "--ohne-reset", "--produktiv", "--nur-checkmk", "--keine")}
    args = [a for a in args if a not in flags]
    only_raw = _opt(args, "--only")
    prof_opt = _opt(args, "--profile")
    ed_opt = _opt(args, "--edition")
    cmk_opt = _opt(args, "--checkmk")
    comment = _opt(args, "--kommentar") or ""
    repo_raw = _opt(args, "--repo")
    repo_opt = repo_raw or "test"
    fmt_opt = _opt(args, "--format") or "tar.gz"
    trust_opt = _opt(args, "--schluessel")
    if repo_raw and repo_raw not in ("test", "freigabe"):
        print(red("--repo: test oder freigabe"))
        return 2
    only = [x.strip() for x in only_raw.split(",") if x.strip()] if only_raw else None
    cmd = args[0] if args else "menu"

    try:
        cfg = config.load()
        interactive = sys.stdin.isatty()
        if cmd in ("menu", "setup") and interactive:
            banner()
        if cfg is None:
            if cmd in ("menu", "setup") and interactive:
                cfg = setup.wizard()
                from .onboarding import finish
                finish(Ctx(cfg))
                cfg = config.load() or cfg
                if cmd == "setup":
                    return 0
            else:
                print(red("updatemanager-checkmk ist noch nicht eingerichtet – bitte einmal interaktiv 'updatemanager-checkmk' starten."))
                return 2
        elif cmd == "setup":
            cfg = setup.wizard(cfg)
            from .onboarding import finish
            finish(Ctx(cfg))
            return 0
        if cmd == "checklist":
            from .onboarding import print_checklist
            return 0 if print_checklist(cfg) else 1

        if cmd == "tick":
            from .scheduler import tick
            return tick(cfg)
        if cmd == "lab":
            return _lab_cli(cfg, args[1:])
        if cmd == "vendor-keys":
            return _vendor_keys(cfg, args[1:])
        if cmd == "releases":
            return print_history(cfg) if "--alle" in argv else print_releases(cfg)
        if cmd == "todo":
            return print_todo(cfg)
        if cmd == "lab-systems":
            return print_lab_systems(cfg)
        if cmd == "os-majors":
            return print_os_majors(cfg)
        if cmd == "os-upgrade" and len(args) == 1:
            return print_os_upgrades(cfg)
        if cmd == "lab-versions":
            from .lab import Lab
            log, remote, api, repo, upd = Ctx(cfg).tools()
            log.echo = False
            from .common import load_state
            cur = (load_state().get("inventory", {}).get(cfg["master"].get("name"), {}) or {}).get("checkmk")
            vs = Lab(upd).older_versions(vbase(cur or ""))
            print(f"Master: {vbase(cur or '') or 'unbekannt'}  –  ältere Versionen ({cfg['checkmk']['edition']}):")
            print("  " + (", ".join(vs) or "keine gefunden"))
            return 0
        if cmd == "web":
            from . import webui
            return webui.cli(cfg, args[1:])
        if cmd == "checkmk-list":
            from .repo import Repo
            rows = Repo(cfg, Log(echo=False)).checkmk_usage()
            if not rows:
                print("Keine Checkmk-Pakete im Repo.")
            for u in rows:
                where = "+".join(x for x, y in (("Test", u["in_test"]), ("Freigabe", u["in_freigabe"])) if y) or "–"
                print(f"{u['profile']:<18} {u['version']:<12} {u['edition']:<10} {u['size'] / 1e6:7.0f} MB  "
                      f"{where:<14} {u['reason']}")
            return 0
        if cmd == "checkmk-localcheck":
            from .notify import localcheck_lines
            print("\n".join(localcheck_lines(cfg)))
            return 0
        if cmd == "notify-test":
            from .notify import Notifier
            ok, err = Notifier(cfg, Log(), flags["--dry-run"]).send(
                "Testnachricht", "ok", ["Die Teams-Benachrichtigung von updatemanager-checkmk funktioniert."])
            print("Gesendet." if ok else red(f"Fehler: {err}"))
            return 0 if ok else 1

        ctx = Ctx(cfg, flags["--dry-run"])
        if cmd == "menu":
            if not interactive:
                print(USAGE)
                return 2
            return main_menu(ctx, show_help)
        if cmd == "status":
            status_view(ctx, wait=False)
            return 0
        if cmd == "prepare":
            if len(args) < 2:
                print(red("Aufruf: updatemanager-checkmk prepare NAME"))
                return 2
            t = config.find_target(cfg, args[1])
            if not t:
                print(red(f"Unbekannt: {args[1]}"))
                return 2
            p = setup.prepare_script(cfg, t, Log())
            print(p or "")
            return 0 if p else 1

        jobs = {
            "check": ("check", lambda u, r, a, rp, lg: u.check_all(only)),
            "inventory": ("erfassen", lambda u, r, a, rp, lg: u.inventory_all(only, pending=True)),
            "refresh": ("erfassen", lambda u, r, a, rp, lg: u.refresh_all(only)),
            "package-lists": ("erfassen", lambda u, r, a, rp, lg: u.inventory_all(only)),
            "repo-sync": ("repo-sync", lambda u, r, a, rp, lg: repo_sync(cfg, lg, r, a, rp, u)),
            "update-os": ("update-os", lambda u, r, a, rp, lg: u.os_update_all(only, not flags["--no-master"])),
            "update-checkmk": ("update-checkmk", lambda u, r, a, rp, lg: u.checkmk_update_all(only, not flags["--no-master"])),
            "maintenance": ("maintenance", lambda u, r, a, rp, lg: u.maintenance(force=flags["--force"])),
            "checkmk-check": ("checkmk-check", lambda u, r, a, rp, lg: _checkmk_check(cfg, u, a, rp)),
            "checkmk-fetch": ("checkmk-download", lambda u, r, a, rp, lg: _need(args, 1, "checkmk-fetch VERSION")
                              and "fehler" not in rp.fetch_version(args[1]).values()),
            "checkmk-import": ("checkmk-import", lambda u, r, a, rp, lg: _need(args, 1, "checkmk-import DATEI")
                               and rp.import_checkmk(args[1], prof_opt, "freigabe" if repo_opt == "freigabe"
                                                     else "test", comment)),
            "release": ("freigabe", lambda u, r, a, rp, lg: _release_cmd(cfg, rp, args, flags, comment, ed_opt)),
            "revoke": ("freigabe", lambda u, r, a, rp, lg: _release_cmd(cfg, rp, args, flags, comment, ed_opt, True)),
            "test-result": ("freigabe", lambda u, r, a, rp, lg: _test_result(cfg, rp, args, comment, ed_opt)),
            "auto-release": ("freigabe", lambda u, r, a, rp, lg: _auto_release(rp)),
            "verify-repo": ("signaturen", lambda u, r, a, rp, lg: rp.verify_all() == 0),
            "checkmk-delete": ("repo-bereinigen", lambda u, r, a, rp, lg: _need(args, 1, "checkmk-delete VERSION")
                               and _checkmk_delete(cfg, rp, args[1], prof_opt, ed_opt)),
            "checkmk-cleanup": ("repo-bereinigen", lambda u, r, a, rp, lg: rp.cleanup_checkmk() >= 0),
            "repo-cleanup": ("repo-bereinigen", lambda u, r, a, rp, lg: _cleanup(rp)),
            "repo-rollback": ("repo-rollback", lambda u, r, a, rp, lg: _need(args, 2, "repo-rollback ID STAND")
                              and _rollback(rp, args[1], args[2])),
            "lab-rollback": ("labor", lambda u, r, a, rp, lg: _lab_rollback(cfg, u, only, cmk_opt, flags)),
            "labtest": ("labortest", lambda u, r, a, rp, lg: _labtest(u, args, flags)),
            "lab-reset": ("labor", lambda u, r, a, rp, lg: _lab_reset(u, args, only)),
            "lab-reset-os": ("labor", lambda u, r, a, rp, lg: _lab_reset_os(u, args, only)),
            "provide": ("freigabe", lambda u, r, a, rp, lg: _provide(cfg, rp, args, prof_opt, comment)),
            "repo-export": ("export", lambda u, r, a, rp, lg: _export(rp, repo_raw or "freigabe", prof_opt,
                                                                       flags["--nur-checkmk"], fmt_opt)),
            "repo-import": ("import", lambda u, r, a, rp, lg: _need(args, 1, "repo-import DATEI")
                            and _import(rp, args[1], repo_opt, trust_opt, comment)),
            "os-upgrade": ("os-upgrade", lambda u, r, a, rp, lg: _os_upgrade_cmd(cfg, u, args, only, flags, comment)),
            "edition-switch": ("edition", lambda u, r, a, rp, lg: u.edition_switch(args[1]) if len(args) > 1
                               else (print(red("Aufruf: updatemanager-checkmk edition-switch EDITION")) or False)),
        }
        if cmd not in jobs:
            print(USAGE)
            return 2
        kind, fn = jobs[cmd]
        log, remote, api, repo, upd = ctx.tools(kind)
        try:
            wait = 3 * 3600 if cmd in ("maintenance", "repo-sync") else 0   # Zeitplan: aufeinander warten
            with run_lock(wait=wait, log=log):
                ok = fn(upd, remote, api, repo, log)
            if kind in ("maintenance", "update-os", "update-checkmk", "edition", "os-upgrade") and \
                    (upd.reports or not ok):
                from .notify import Notifier
                Notifier(cfg, log, flags["--dry-run"]).report(kind, ok, upd.reports, upd.blocked,
                                                              manual=bool(os.environ.get("UMC_MANUAL")))
        finally:
            repo.flush_sig_alerts()
            log.info(f"Log: {log.path}")
            log.close()
        return 0 if ok else 1
    except Abort:
        print("Abgebrochen.")
        return 130
    except RuntimeError as e:
        print(red(str(e)))
        return 3
