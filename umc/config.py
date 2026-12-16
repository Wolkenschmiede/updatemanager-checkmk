"""Konfiguration (conf/config.json): Standardwerte, Laden, Speichern, Prüfregeln."""
import copy
import json
import os
import re

from .common import CONF_FILE, SECRETS_DIR, parse_weekdays

MASTER_DEFAULT = {
    "name": "zentrale",          # Anzeigename
    "host": "",                  # IP/Hostname aus Sicht des Update-Servers
    "site": "",                  # Checkmk-Site auf dem Master
    "ssh_port": 22,
    "jumphost": "",
    "checkmk_host": "",          # Hostname des Masters IN Checkmk (fuer Downtime)
    "api_url": "",
    "api_user": "svc-update",
    "api_secret_file": str(SECRETS_DIR / "cmk-secret"),
    "api_verify_tls": True,
    "channel": "freigabe",       # freigabe = Repo 2 (nur Freigegebenes), sofort = Repo 1 (ungetestet)
}

CUSTOMER_DEFAULT = {
    "name": "",
    "host": "",
    "site": "",                  # Remote Site (leer = nur OS-Updates)
    "ssh_port": 22,
    "jumphost": "",
    "checkmk_host": "",          # Hostname der VM in Checkmk (fuer Downtime)
    "enabled": True,
    "notes": "",
    "channel": "freigabe",       # freigabe = Repo 2 (nur Freigegebenes), sofort = Repo 1 (ungetestet)
}

LAB_DEFAULT = {
    "name": "",
    "host": "",
    "site": "",                  # Site im Labor (leer = nur OS-Tests)
    "ssh_port": 22,
    "jumphost": "",
    "checkmk_host": "",          # Hostname in Checkmk (fuer Downtime, meist leer)
    "enabled": True,
    "notes": "",
    "role": "labor",             # bekommt alles aus dem Test-Repo (Repo 1)
    "api_url": "",               # optional: REST-API der Labor-Site (Versionspruefung nach dem Test)
    "api_user": "",
    "api_secret_file": "",
    "api_verify_tls": True,
}

DEFAULTS = {
    "version": 1,
    "repo": {
        "root": "/srv/repo",
        "filter_mode": "packages",       # apt: packages = nur benoetigte Pakete, full = alles
        "gpg_key": "",                   # Freigabe-Repo (Repo 2) – dem vertrauen Kunden und Master
        "test_gpg_key": "",              # Test-Repo (Repo 1) – nur Labor und Kanal "Sofort"
        "test_listen_port": 8081,        # Test-Repo aus Sicht des Update-Servers (nur lokal, fuer den Tunnel)
        "listen_host": "127.0.0.1",      # Repo aus Sicht des Update-Servers
        "listen_port": 80,
        "tunnel_port": 3142,             # Port auf den Satelliten: Repo 2 (Freigabe)
        "test_tunnel_port": 3143,        # Port auf Labor-Systemen und im Kanal Sofort: Repo 1 (Test)
        "full_verify_days": 7,           # rpm-Spiegel: alle Pakete spaetestens nach so vielen Tagen erneut pruefen
        "sync_retries": 3,
        "sync_retry_wait_s": 120,
        "sync_timeout_min": 240,         # max. Dauer je Spiegel-Abgleich, danach Abbruch
    },
    "ssh": {
        "user": "svc-update",
        "key": "~/.ssh/svc-update",
        "connect_timeout": 10,
        "jumphost": "",
    },
    "os_profiles": {},                   # automatisch erkannte Betriebssysteme (id -> Spiegel)
    "master": copy.deepcopy(MASTER_DEFAULT),
    "customers": [],
    "checkmk": {
        "edition": "community",
        "auto_patch": True,
        "credentials_file": str(SECRETS_DIR / "checkmk-download"),
        "signing_fprs": [],              # erlaubte Checkmk-Schluessel; leer = offizieller Checkmk-Schluessel
                                         # (Signaturpruefung ist Pflicht und nicht abschaltbar)
        "backup": "no-past",             # full | no-past | none
        "keep_backups": 3,
        "auto_rollback": True,
        "major_download": True,          # neue Major-Versionen sofort ins Repo laden
        "major_auto": True,              # Major-Updates automatisch im Wartungsfenster (mit Regelpruefung)
        "min_patch": {},                 # optional: {"2.6.0": "2.5.0p20"} Mindest-Patchstand vor Major-Schritt
        "repo_cleanup": True,            # Checkmk-Pakete aus dem Repo loeschen, sobald keine Site sie mehr braucht
        "omd_cleanup": True,             # nach erfolgreichem Update ungenutzte Checkmk-Versionen auf dem System entfernen
    },
    "release": {
        # mode: manuell = nur per Klick/Befehl, nach_test = automatisch nach bestandenem Labortest,
        #       ungetestet = automatisch ohne Test (wie bis 0.4.6). wait_days: Wartezeit vor der automatischen Freigabe
        "checkmk": {"mode": "manuell", "wait_days": 0},
        "os": {"mode": "nach_test", "wait_days": 1, "ohne_labor": "manuell"},
        "os_profile": {},                # Abweichungen je Betriebssystem, z. B. {"rocky-9": {"mode": "ungetestet"}}
        "major_manual": True,            # neue Checkmk-Major-Versionen immer nur manuell freigeben
    },
    "retention": {
        # je Repo: so viele Checkmk-Versionen (je Edition) und OS-Staende (je Betriebssystem) behalten;
        # max_age_days: aeltere Eintraege loeschen (0 = kein Hoechstalter). Was installiert ist, bleibt immer.
        "test": {"checkmk_versions": 3, "os_snapshots": 10, "max_age_days": 30},
        "freigabe": {"checkmk_versions": 10, "os_snapshots": 30, "max_age_days": 0},
    },
    "schedule": {
        "weekdays": "Mon",
        "start": "09:00",
        "end": "12:00",
        "timezone": "Europe/Berlin",
        "repo_sync": "05:30",
        "os_update": True,
        "include_master_os": True,
        "checkmk_update": True,
        "min_minutes_left": 20,
    },
    "updates": {
        "batch_size": 0,                 # Kunden gleichzeitig (OS + Checkmk), 0 = alle auf einmal
        "downtime_min": 60,
        "reboot_timeout_min": 15,
        "site_start_timeout_min": 5,
    },
    "ntp_server": "",
    "notify": {
        "teams": False,                  # Benachrichtigung in einen Teams-Kanal (Webhook)
        "teams_webhook_file": str(SECRETS_DIR / "teams-webhook"),
        "mode": "always",                # always = nach jedem Lauf, problems = nur bei Fehlern/Hinweisen
        "manual_runs": False,            # auch bei Laeufen, die im Menue gestartet wurden
        "checkmk_localcheck": False,     # Status als Checkmk-Services auf dem Update-Server
        # die folgenden Meldungen kommen unabhaengig von 'mode' (sofort, je Ereignis einmal):
        "new_versions": True,            # neue Checkmk-Versionen / OS-Staende im Test-Repo
        "test_results": True,            # Ergebnis jedes Labortests
        "remind_days": 3,                # Erinnerung, wenn eine Freigabe so viele Tage wartet (0 = aus)
        "os_major": True,                # Hinweis: fuer ein System gibt es eine neue OS-Major-Version
        "os_latest": {},                 # neueste OS-Major-Versionen ueberschreiben, z. B. {"ubuntu": "26.04"}
    },
    "lab": {
        "enabled": False,                # Labormodus: Testsysteme zuruecksetzen (nur Testumgebung!)
    },
    "lab_systems": [],                   # Labor-Systeme (wie Kunden, bekommen alles aus dem Test-Repo)
    "labtest": {
        "auto": True,                    # nach dem Repo-Sync neue Staende automatisch im Labor testen
        "checkmk": True,                 # Checkmk-Versionen testen
        "os": True,                      # OS-Staende testen
        "major": True,                   # auch neue Checkmk-Major-Versionen (Freigabe bleibt manuell)
        "start": "labor",                # Ausgangsstand Checkmk-Test: "labor" = installierter Stand des Labors
                                         # (neue Version bleibt danach installiert), "produktiv" = vorher auf den
                                         # Produktivstand (neueste Version in Repo 2) zuruecksetzen
        "rollback": True,                # technische Pruefung fehlgeschlagen -> zurueck auf den vorherigen Stand
        "web_check": True,               # Weboberflaeche der Site muss nach dem Update antworten
        "os_upgrade": True,              # neue OS-Major-Versionen (Upgrade-Weg) automatisch auf EINEM Labor-System
                                         # mit dem alten OS testen – es bleibt danach auf dem neuen OS
    },
    "os_upgrade": {
        "enabled": True,                 # freigegebene OS-Major-Upgrades im Wartungsfenster einspielen
        "min_minutes_left": 90,          # ein Upgrade nur beginnen, wenn das Fenster noch so lange offen ist
        "max_per_window": 0,             # hoechstens so viele Systeme je Wartungsfenster (0 = ohne Grenze)
        "reboot_timeout_min": 120,       # so lange nach dem Neustart auf das neue OS warten (Leapp: 2 Neustarts)
        "downtime_min": 180,             # Downtime im Master waehrend eines Upgrades
        "min_free_mb": 0,                # frei auf / (0 = Standard je Weg: apt/zypper 4000, Leapp 6000)
    },
    "web": {
        "listen": "127.0.0.1",           # 127.0.0.1 = nur lokal (Zugriff per SSH-Tunnel), 0.0.0.0 = im Netz
        "port": 8470,
        "tls": False,                    # HTTPS (Zertifikat: updatemanager-checkmk web tls)
        "cert": str(SECRETS_DIR / "web-cert.pem"),
        "key": str(SECRETS_DIR / "web-key.pem"),
        "session_hours": 12,
    },
}


def default_config():
    return copy.deepcopy(DEFAULTS)


def _merge(base, over):
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v
    return base


def load():
    if not CONF_FILE.exists():
        return None
    data = json.loads(CONF_FILE.read_text())
    cfg = _merge(default_config(), data)
    cfg["customers"] = [_merge(copy.deepcopy(CUSTOMER_DEFAULT), c) for c in cfg.get("customers", [])]
    cfg["lab_systems"] = [_merge(copy.deepcopy(LAB_DEFAULT), dict(t, role="labor"))
                          for t in cfg.get("lab_systems", [])]
    migrate(cfg)
    return cfg


def migrate(cfg):
    """Ältere Konfigurationen (nur Ubuntu, Version 0.1) in OS-Profile umwandeln."""
    cfg["checkmk"].pop("require_hash", None)      # bis 0.4.5: durch die Signaturpruefung ersetzt
    cfg["checkmk"].pop("verify_signature", None)  # ab 0.4.6: Signaturpruefung ist Pflicht
    keep = cfg["repo"].pop("keep_snapshots", None)  # ab 0.4.7: Aufbewahrung je Repo (retention)
    if keep and "retention_migrated" not in cfg["repo"]:
        fr = cfg["retention"]["freigabe"]
        fr["os_snapshots"] = max(int(fr["os_snapshots"]), int(keep))
    cfg["repo"]["retention_migrated"] = True
    lt = cfg.get("labtest", {})
    if "reset" in lt:                             # bis 0.5.2: Labor immer auf den Produktivstand zuruecksetzen
        lt.pop("reset")
        if lt.get("start") not in ("labor", "produktiv"):
            lt["start"] = "labor"
    from .osprofiles import default_gpg_keys
    for p in cfg.get("os_profiles", {}).values():  # ab 0.4.6: Herstellerschluessel fuer rpm-Spiegel
        if p.get("family") in ("dnf", "zypper") and "gpg_keys" not in p:
            p["gpg_keys"] = default_gpg_keys(p)
    r = cfg["repo"]
    legacy = {k: r.pop(k) for k in ("ubuntu_mirror", "dists", "components", "codename") if k in r}
    if legacy.get("codename") and not cfg["os_profiles"]:
        cn = legacy["codename"]
        pid = f"ubuntu-{cn}"
        cfg["os_profiles"][pid] = {
            "id": pid, "family": "apt", "distro": "ubuntu", "version": "", "codename": cn,
            "label": f"Ubuntu ({cn})", "cmk_tag": cn, "enabled": True, "note": "", "repos": [],
            "mirrors": [{"dist": d, "url": legacy.get("ubuntu_mirror", "http://archive.ubuntu.com/ubuntu"),
                         "components": legacy.get("components", ["main", "universe"])}
                        for d in legacy.get("dists", [cn, f"{cn}-updates", f"{cn}-security"])],
        }


def save(cfg):
    CONF_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONF_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
    os.chmod(tmp, 0o640)
    os.replace(tmp, CONF_FILE)


def new_customer():
    return copy.deepcopy(CUSTOMER_DEFAULT)


def find_customer(cfg, name):
    return next((c for c in cfg["customers"] if c["name"] == name), None)


def new_lab():
    return copy.deepcopy(LAB_DEFAULT)


def find_lab(cfg, name):
    return next((t for t in cfg.get("lab_systems", []) if t["name"] == name), None)


def find_target(cfg, name):
    """Kunde, Labor-System oder Master mit diesem Namen (oder None)."""
    if cfg["master"].get("name") == name and cfg["master"].get("host"):
        return master_target(cfg)
    return find_customer(cfg, name) or find_lab(cfg, name)


def all_names(cfg):
    return {c["name"] for c in cfg["customers"]} | {t["name"] for t in cfg.get("lab_systems", [])} | \
        ({cfg["master"]["name"]} if cfg["master"].get("name") else set())


def master_target(cfg):
    m = dict(cfg["master"])
    m.setdefault("name", "master")
    m["role"] = "master"
    return m


# ---------------------------------------------------------------- Kanaele (Test- und Freigabe-Repo)
CHANNELS = {"freigabe": "nur Freigegebenes (Repo 2)", "sofort": "auch Ungetestetes (Repo 2 + Repo 1)"}


def channel_of(t):
    """freigabe | sofort | labor"""
    if t.get("role") == "labor":
        return "labor"
    return t.get("channel") if t.get("channel") in CHANNELS else "freigabe"


def repo_kind(t):
    """'freigabe' = nur Repo 2; 'test' = Repo 2 und zusätzlich Repo 1 (Labor, Kanal Sofort)."""
    return "test" if channel_of(t) in ("sofort", "labor") else "freigabe"


def release_policy(cfg, stream):
    """Freigabe-Regel für 'checkmk' oder ein OS-Profil: {'mode', 'wait_days', 'ohne_labor'}."""
    r = cfg["release"]
    if stream == "checkmk":
        return dict(r["checkmk"])
    pol = dict(r["os"])
    pol.update(r.get("os_profile", {}).get(stream, {}))
    return pol


def api_url_default(host, site, https=False):
    if not host or not site:
        return ""
    return f"{'https' if https else 'http'}://{host}/{site}/check_mk/api/1.0"


# ---------------------------------------------------------------- Pruefregeln
def v_name(s):
    return None if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,40}", s) else \
        "Nur Buchstaben, Ziffern und _ . - (max. 41 Zeichen)"


def v_site(s):
    return None if re.fullmatch(r"[a-z][a-z0-9_]{0,15}", s) else \
        "Site-Name: Kleinbuchstaben, Ziffern, _ ; beginnt mit Buchstabe; max. 16 Zeichen"


def v_site_opt(s):
    return None if s == "" else v_site(s)


def v_host(s):
    return None if re.fullmatch(r"[A-Za-z0-9_.:\-\[\]]+", s) else "Ungültige Adresse"


def v_time(s):
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
    if not m or int(m[1]) > 23 or int(m[2]) > 59:
        return "Format HH:MM, z. B. 09:00"
    return None


def norm_time(s):
    h, m = s.split(":")
    return f"{int(h):02d}:{int(m):02d}"


def v_weekdays(s):
    try:
        parse_weekdays(s)
        return None
    except ValueError as e:
        return str(e)
