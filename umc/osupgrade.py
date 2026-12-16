"""OS-Major-Upgrades (z. B. Ubuntu 24.04 -> 26.04, Debian 12 -> 13, AlmaLinux 9 -> 10, Leap 15.6 -> 16.0).

Ablauf wie bei Checkmk:
  1. Repo-Sync: Gibt es für ein System eine neue Major-Version, legt der Update-Manager das Ziel-Betriebssystem als
     eigenes Profil an, spiegelt es (Paketliste der Systeme mit dem alten OS) nach Repo 1 und lädt die laufenden
     Checkmk-Versionen dafür.
  2. Labortest: Ein Labor-System mit dem alten OS wird über den Tunnel aus Repo 1 umgestellt (Probelauf,
     Checkmk-Paketwechsel, Upgrade, Neustart, Prüfung). Es bleibt danach auf dem neuen OS.
  3. Deine Prüfung im Labor, dann Freigabe – immer von Hand, für ausgewählte Systeme (alle vorausgewählt).
  4. Wartungsfenster: die freigegebenen Systeme nacheinander, Kunden zuerst, der Master zuletzt; beim ersten
     Fehler ist Schluss.

Upgrade-Wege: apt (Ubuntu, Debian: Paketquellen umstellen, upgrade --without-new-pkgs, dist-upgrade),
Leapp (RHEL, Oracle Linux; AlmaLinux und CentOS Stream über ELevate) und zypper dup (openSUSE Leap).
Ohne unterstützten Weg (Rocky Linux, SLES 15 -> 16) bleibt es bei der Meldung – Upgrade von Hand.

Auf den Systemen läuft dafür ein kleines Hilfsprogramm (kommt mit der Vorbereitung, per sudo aufrufbar), das nur
feste Aktionen kann: Paketquellen umstellen, den Versions-Link der Site beiseitelegen, Leapp starten.
"""
import re
import time

from .cmkapi import COMMENT
from .common import load_state, now, record, stamp, vbase, vparse
from .config import master_target, repo_kind
from .keys import PROD, TEST
from .osprofiles import adapter, default_profile, edition_of_site_version, os_major, profile_id

HELPER = "/usr/local/sbin/updatemanager-osupgrade"
HELPER_VERSION = 1

# Ubuntu: nur LTS-Versionen (Upgrade immer zur nächsten LTS). Debian: jede Version.
APT_RELEASES = {
    "ubuntu": [("20.04", "focal"), ("22.04", "jammy"), ("24.04", "noble"), ("26.04", "resolute")],
    "debian": [("11", "bullseye"), ("12", "bookworm"), ("13", "trixie"), ("14", "forky")],
}
PRETTY = {
    "ubuntu": lambda v, c: f"Ubuntu {v} LTS",
    "debian": lambda v, c: f"Debian GNU/Linux {v} ({c})",
    "rhel": lambda v, c: f"Red Hat Enterprise Linux {v}",
    "almalinux": lambda v, c: f"AlmaLinux {v}",
    "ol": lambda v, c: f"Oracle Linux Server {v}",
    "centos": lambda v, c: f"CentOS Stream {v}",
    "rocky": lambda v, c: f"Rocky Linux {v}",
    "opensuse-leap": lambda v, c: f"openSUSE Leap {v}",
    "sles": lambda v, c: f"SUSE Linux Enterprise Server {v}",
}
METHODS = {"ubuntu": "apt", "debian": "apt", "rhel": "leapp", "ol": "leapp", "almalinux": "leapp",
           "centos": "leapp", "opensuse-leap": "zypper"}
METHOD_TEXT = {"apt": "apt (Paketquellen umstellen, dist-upgrade)", "leapp": "Leapp",
               "zypper": "zypper dup"}
LEAPP_FLAVOR = {"rhel": "rhel", "ol": "ol", "almalinux": "elevate", "centos": "elevate"}
ELEVATE_DATA = {"almalinux": "leapp-data-almalinux", "centos": "leapp-data-centos"}
ELEVATE_KEY = "https://repo.almalinux.org/elevate/RPM-GPG-KEY-ELevate"
NOT_POSSIBLE = {
    "rocky": "Für Rocky Linux gibt es keinen unterstützten In-place-Weg (ELevate unterstützt Rocky seit 11/2025 "
             "nicht mehr) – neu installieren und die Site übernehmen.",
    "sles": "SLES 15 → 16 geht nur über das SUSE Distribution Migration System (Live-Image, Registrierung bei "
            "SCC/RMT) – nicht über den Tunnel. Upgrade von Hand nach der SUSE-Anleitung.",
}
FREE_MB = {"apt": 4000, "leapp": 6000, "zypper": 4000}
OPEN = ("neu", "im_test", "test_ok", "test_fehler")
STATUS = {"neu": "wartet auf den Labortest", "im_test": "Labortest läuft", "test_ok": "Labortest bestanden",
          "test_fehler": "Labortest fehlgeschlagen", "freigegeben": "freigegeben",
          "zurueckgezogen": "Freigabe zurückgezogen", "nicht_moeglich": "nur von Hand"}
SYS_STATUS = {"freigegeben": "wartet aufs Wartungsfenster", "laeuft": "läuft", "fertig": "fertig",
              "fehler": "fehlgeschlagen", "zurueckgezogen": "zurückgezogen"}

# ================================================================ Hilfsprogramm auf den Systemen
HELPER_SCRIPT = r"""#!/bin/bash
# updatemanager-checkmk – Hilfsprogramm für OS-Major-Upgrades (Version 1)
# Wird vom Update-Server per sudo aufgerufen und kann nur diese festen Aktionen:
#   version                          Version dieses Hilfsprogramms
#   sources apt|dnf|zypper ALT NEU   Paketquellen des Update-Managers auf das neue Betriebssystem umstellen
#   site-hide SITE / site-show SITE  Versions-Link der Site beiseitelegen / zurückholen (Checkmk-Paketwechsel)
#   dpkg-repair                      abgebrochene Paketinstallation fortsetzen (dpkg --configure -a)
#   leapp-repos ALT NEU test|prod    Ziel-Repos für Leapp aus der Repo-Datei des Update-Managers ableiten
#   leapp preupgrade|upgrade rhel|ol|elevate
#   leapp-report                     Blocker aus dem Leapp-Bericht
set -uo pipefail
HV=1
R="${UMC_OSUP_ROOT:-}"          # nur für Tests (sudo setzt die Umgebung zurück)
BK="$R/root/updatemanager-backup-sources"
die() { echo "updatemanager-osupgrade: $*" >&2; exit 2; }
name_ok() { [[ "${1:-}" =~ ^[a-z0-9][a-z0-9._-]{0,40}$ ]] || die "ungültiger Name: ${1:-}"; }
cmd="${1:-}"
case "$cmd" in
version)
  echo "$HV" ;;
sources)
  fam="${2:-}"; from="${3:-}"; to="${4:-}"; name_ok "$from"; name_ok "$to"
  mkdir -p "$BK" || die "$BK nicht anlegbar"
  case "$fam" in
  apt)
    f="$R/etc/apt/sources.list.d/updatemanager.sources"
    [ -f "$f" ] || die "$f fehlt"
    cp -p "$f" "$BK/updatemanager.sources.$from" || die "Sicherung fehlgeschlagen"
    sed -i -E "s/^Suites:[[:space:]]+${from}\$/Suites: ${to}/" "$f" || die "Umstellung fehlgeschlagen"
    grep -qE "^Suites:[[:space:]]+${to}\$" "$f" || die "Umstellung fehlgeschlagen"
    ;;
  dnf|zypper)
    if [ "$fam" = dnf ]; then d="$R/etc/yum.repos.d"; else d="$R/etc/zypp/repos.d"; fi
    fm="${from##*-}"; tm="${to##*-}"; n=0
    for f in "$d"/updatemanager*.repo; do
      [ -e "$f" ] || continue
      cp -p "$f" "$BK/$(basename "$f").$from" || die "Sicherung fehlgeschlagen"
      sed -i -e "s#/rpm/${from}/#/rpm/${to}/#g" "$f" || die "Umstellung fehlgeschlagen"
      if [ "$fam" = dnf ] && [[ "$fm" =~ ^[0-9]+$ ]] && [[ "$tm" =~ ^[0-9]+$ ]]; then
        # Schlüssel des Herstellers für die neue Major-Version (z. B. RPM-GPG-KEY-AlmaLinux-9 -> -10)
        sed -i -E "/^gpgkey=/ s#(RPM-GPG-KEY-[A-Za-z]+)-${fm}([[:space:]]|\$)#\1-${tm}\2#g" "$f"
        # ELevate-Repo (Leapp-Werkzeuge) gibt es nur für das alte OS: abschalten
        sed -i -E '/^\[umc-(test-)?elevate\]/,/^\[/ s/^enabled=1/enabled=0/' "$f"
      fi
      n=$((n+1))
    done
    [ "$n" -gt 0 ] || die "keine Repo-Dateien des Update-Managers in $d"
    ;;
  *) die "unbekannte Paketverwaltung: $fam" ;;
  esac
  echo "Paketquellen: $from -> $to" ;;
site-hide|site-show)
  s="${2:-}"; [[ "$s" =~ ^[A-Za-z0-9_]{1,16}$ ]] || die "ungültige Site: $s"
  d="$R/opt/omd/sites/$s"; [ -d "$d" ] || die "Site $s nicht gefunden"
  if [ "$cmd" = site-hide ]; then
    [ -L "$d/version" ] && { mv "$d/version" "$d/_version" || die "mv fehlgeschlagen"; }
    [ -L "$d/_version" ] || die "Versions-Link von $s fehlt"
  else
    [ -L "$d/_version" ] && { mv "$d/_version" "$d/version" || die "mv fehlgeschlagen"; }
    [ -L "$d/version" ] || die "Versions-Link von $s fehlt"
  fi
  echo "ok" ;;
dpkg-repair)
  DEBIAN_FRONTEND=noninteractive dpkg --configure -a --force-confdef --force-confold ;;
leapp-repos)
  from="${2:-}"; to="${3:-}"; kind="${4:-}"; name_ok "$from"; name_ok "$to"
  src="$R/etc/yum.repos.d/updatemanager-checkmk.repo"; [ -f "$src" ] || die "$src fehlt"
  out="$R/etc/leapp/files/leapp_upgrade_repositories.repo"
  mkdir -p "$(dirname "$out")" || die "Verzeichnis nicht anlegbar"
  if [ -f "$out" ] && [ ! -f "$out.umc-orig" ]; then cp -p "$out" "$out.umc-orig"; fi
  case "$kind" in test|prod) ;; *) die "test oder prod" ;; esac
  # Ziel-Repos: dieselben Repos wie bisher, aber vom neuen Betriebssystem. Paketsignaturen prüft Leapp mit den
  # Schlüsseln des Ziel-Betriebssystems; die Pakete hat der Update-Server vorher gegen den Hersteller geprüft.
  awk -v from="$from" -v to="$to" -v kind="$kind" '
    /^\[/ { n = substr($0, 2, length($0) - 2); keep = 0
            if (kind == "test") keep = (index(n, "umc-test-") == 1 && n != "umc-test-checkmk")
            else keep = (index(n, "umc-") == 1 && index(n, "umc-test-") != 1 && n != "umc-checkmk")
            if (n ~ /^umc-(test-)?elevate$/) keep = 0
            if (keep) { sub(/^umc-(test-)?/, "", n); print "[umc-target-" n "]"; print "name=updatemanager-checkmk " to " " n }
            next }
    !keep { next }
    /^(name|gpgkey|repo_gpgcheck|skip_if_unavailable)=/ { next }
    /^baseurl=/ { gsub("/rpm/" from "/", "/rpm/" to "/") }
    { print }' "$src" > "$out" || die "Schreiben fehlgeschlagen"
  grep -q '^\[umc-target-' "$out" || die "keine Ziel-Repos gefunden ($kind)"
  echo "Leapp-Ziel-Repos: $out" ;;
leapp)
  phase="${2:-}"; flavor="${3:-}"
  case "$phase" in preupgrade|upgrade) ;; *) die "preupgrade oder upgrade" ;; esac
  args=()
  case "$flavor" in rhel) args+=(--no-rhsm) ;; ol) args+=(--oraclelinux) ;; elevate) ;; *) die "rhel, ol oder elevate" ;; esac
  command -v leapp >/dev/null 2>&1 || die "leapp ist nicht installiert"
  leapp "$phase" ${args[@]+"${args[@]}"} ;;
leapp-report)
  f="$R/var/log/leapp/leapp-report.txt"; [ -f "$f" ] || die "kein Leapp-Bericht"
  awk '/^Risk Factor: high \(inhibitor\)/ { inh = 1; next }
       inh && /^Title:/ { sub(/^Title:[[:space:]]*/, ""); print "BLOCKER: " $0; inh = 0 }' "$f" ;;
*)
  die "unbekannte Aktion: $cmd" ;;
esac
"""


# ================================================================ Upgrade-Wege
def next_major(distro, version):
    """Nächste Major-Version (immer nur EIN Schritt: Ubuntu-LTS zu LTS, Debian/EL +1, Leap 15.x -> 16.0)."""
    distro = (distro or "").lower()
    cur = os_major(distro, version)
    if not cur:
        return None
    if distro in APT_RELEASES:
        for v, _ in APT_RELEASES[distro]:
            if os_major(distro, v) > cur:
                return v
        return str(cur[0] + 1) if distro == "debian" else None
    if distro == "opensuse-leap":
        return "16.0" if cur[0] == 15 else f"{cur[0] + 1}.0"
    return str(cur[0] + 1)


def target_osr(distro, version):
    """Ausgedachtes /etc/os-release des Ziel-Betriebssystems (für Profil und Checkmk-Paketname) oder None."""
    distro = (distro or "").lower()
    code = ""
    if distro in APT_RELEASES:
        code = dict(APT_RELEASES[distro]).get(version, "")
        if not code:
            return None
    like = {"ubuntu": "debian", "debian": "", "opensuse-leap": "suse opensuse", "sles": "suse"}.get(distro, "rhel")
    pretty = PRETTY.get(distro, lambda v, c: f"{distro} {v}")(version, code)
    return {"ID": distro, "ID_LIKE": like, "VERSION_ID": version, "VERSION_CODENAME": code, "PRETTY_NAME": pretty}


def path_for(src_p, new_version):
    """{'to', 'to_label', 'method', 'reason', 'osr'} für ein Quell-Profil und die neueste Major-Version."""
    distro = src_p.get("distro", "")
    nxt = next_major(distro, src_p.get("version")) or new_version
    a, b = os_major(distro, nxt), os_major(distro, new_version)
    if a and b and a > b:                       # nie über die neueste bekannte Version hinaus
        nxt = new_version
    osr = target_osr(distro, nxt)
    reason = NOT_POSSIBLE.get(distro, "")
    if not osr and not reason:
        reason = f"Codename von {distro} {nxt} unbekannt – Update-Manager aktualisieren"
    method = METHODS.get(distro) if not reason else None
    to = profile_id(osr) if osr else f"{distro}-{nxt}"
    label = osr["PRETTY_NAME"] if osr else f"{distro} {nxt}"
    return {"to": to, "to_label": label, "version": nxt, "method": method, "reason": reason, "osr": osr}


def _key(src, tgt):
    return f"{src}>{tgt}"


# ================================================================ Daten (state.json -> freigaben.upgrade)
def entries():
    from .release import data
    return data().get("upgrade", {})


def _upd(fn):
    from .release import _update
    _update(lambda d: fn(d.setdefault("upgrade", {})))


def _hist(e, event, text="", by=None):
    from .release import _hist as h
    h(e, event, text, by)


def _who():
    from .release import who
    return who()


def find(key_or_profile):
    """Eintrag zu 'quelle>ziel' oder zum Quell- bzw. Ziel-Profil (neuester zuerst) – oder None."""
    es = entries()
    if key_or_profile in es:
        return es[key_or_profile]
    cands = [e for e in es.values() if key_or_profile in (e.get("from"), e.get("to"))]
    cands.sort(key=lambda e: e.get("found", ""), reverse=True)
    return cands[0] if cands else None


def production_targets(cfg):
    ts = [c for c in cfg["customers"] if c.get("enabled", True)]
    if cfg["master"].get("host"):
        ts.append(master_target(cfg))
    return ts


def systems_on(cfg, pid):
    """Kunden und Master, die gerade dieses Betriebssystem haben (laut letzter Erfassung), Master zuletzt."""
    inv = load_state().get("inventory", {})
    return [t["name"] for t in production_targets(cfg) if (inv.get(t["name"]) or {}).get("profile") == pid]


def hidden_target(cfg, pid):
    """Ziel-Profil eines OS-Upgrades, das noch nicht freigegeben ist (gehört nicht in die normalen OS-Freigaben)."""
    p = cfg["os_profiles"].get(pid) or {}
    return bool(p.get("upgrade_from")) and not p.get("upgrade_released")


def text(cfg, e):
    """Kurzer Satz zum Stand eines Upgrade-Wegs (für Menü, Weboberfläche, Teams)."""
    t = _text(cfg, e)
    if e.get("hint") and e.get("status") in ("neu", "im_test", "test_ok", "test_fehler", "freigegeben"):
        t += f" · Hinweis: {e['hint']}"
    return t


def _text(cfg, e):
    st = e.get("status")
    if st == "nicht_moeglich":
        return e.get("reason") or "nur von Hand"
    if st == "freigegeben":
        sy = e.get("systems") or {}
        open_ = [n for n, x in sy.items() if x.get("status") == "freigegeben"]
        done = [n for n, x in sy.items() if x.get("status") == "fertig"]
        bad = [n for n, x in sy.items() if x.get("status") == "fehler"]
        parts = []
        if open_:
            parts.append("im nächsten Wartungsfenster: " + ", ".join(open_))
        if done:
            parts.append("fertig: " + ", ".join(done))
        if bad:
            parts.append("FEHLER: " + ", ".join(bad))
        return "freigegeben – " + ("; ".join(parts) or "keine Systeme ausgewählt")
    if st == "test_ok":
        return "technische Prüfung im Labor bestanden – bereit für deine Prüfung und die Freigabe"
    if st == "test_fehler":
        t = e.get("test") or {}
        return "technische Prüfung im Labor fehlgeschlagen" + (f": {t.get('comment')}" if t.get("comment") else "")
    if st == "im_test":
        return "Labortest läuft"
    if st == "zurueckgezogen":
        return "Freigabe zurückgezogen"
    note = e.get("note") or ""
    return "wartet auf den Labortest" + (f" – {note}" if note else "")


# ================================================================ Ablauf
class OsUpgrade:
    def __init__(self, upd):
        self.upd, self.cfg, self.log = upd, upd.cfg, upd.log
        self.remote, self.repo, self.api, self.dry = upd.remote, upd.repo, upd.api, upd.dry
        self.oc = self.cfg.get("os_upgrade", {})

    # ------------------------------------------------------------ Repo-Sync: Ziele anlegen
    def discover(self):
        """Neue Major-Versionen erkennen, Upgrade-Wege und Ziel-Profile anlegen. Liefert neue Einträge."""
        from .osprofiles import newer_os_major
        inv = load_state().get("inventory", {})
        names = [t["name"] for t in production_targets(self.cfg)] + \
                [t["name"] for t in self.cfg.get("lab_systems", []) if t.get("enabled", True)]
        wanted = {}
        for n in names:
            i = inv.get(n) or {}
            new = newer_os_major(i.get("os_id"), i.get("os_version"), self.cfg["notify"].get("os_latest"))
            if new and i.get("profile") in self.cfg["os_profiles"]:
                wanted.setdefault(i["profile"], new)
        fresh = []
        for src, new in sorted(wanted.items()):
            sp = self.cfg["os_profiles"][src]
            pa = path_for(sp, new)
            key = _key(src, pa["to"])
            if key not in entries():
                e = {"key": key, "from": src, "to": pa["to"], "from_label": sp.get("label", src),
                     "to_label": pa["to_label"], "to_version": pa["version"], "method": pa["method"],
                     "reason": pa["reason"], "found": now().isoformat(timespec="seconds"),
                     "status": "nicht_moeglich" if pa["reason"] else "neu", "systems": {}, "checkmk": {},
                     "test": None, "release": None}
                if not self.dry:
                    def add(d, e=e):
                        if e["key"] not in d:
                            d[e["key"]] = e
                            _hist(e, "neu", f"{e['from_label']} → {e['to_label']}", "sync")
                    _upd(add)
                fresh.append(key)
                self.log.info(f"OS-Upgrade erkannt: {sp.get('label', src)} → {pa['to_label']}"
                              + (f" ({pa['reason']})" if pa["reason"] else f" – Weg: {METHOD_TEXT[pa['method']]}"))
            if not pa["reason"]:
                self._ensure_target(sp, pa)
        return fresh

    def _ensure_target(self, sp, pa):
        from . import config
        tid = pa["to"]
        changed = False
        if tid not in self.cfg["os_profiles"]:
            p = default_profile(pa["osr"])
            if not p:
                return
            p.update(upgrade_from=sp["id"], upgrade_released=False)
            self.cfg["os_profiles"][tid] = p
            changed = True
            if p["family"] == "apt" and not self.dry:      # Signaturschlüssel des Herstellers für aptly (wie Einrichtung)
                from pathlib import Path
                from .common import run
                for kr in ("/usr/share/keyrings/ubuntu-archive-keyring.gpg",
                           "/usr/share/keyrings/debian-archive-keyring.gpg"):
                    if Path(kr).exists():
                        run(["gpg", "--no-default-keyring", "--keyring", "trustedkeys.gpg", "--import", kr], self.log,
                            quiet=True)
            self.log.info(f"  Ziel-Betriebssystem {p['label']} als Profil {tid} angelegt – wird ab jetzt gespiegelt")
            if p.get("note"):
                self.log.warn(f"  {p['note']}")
        if sp.get("distro") in ELEVATE_DATA and not any(r.get("name") == "elevate" for r in sp.get("repos", [])):
            m = (sp.get("version") or "").split(".")[0]
            sp.setdefault("repos", []).append({"name": "elevate", "enabled": True,
                                               "url": f"https://repo.almalinux.org/elevate/el{m}/x86_64/"})
            if ELEVATE_KEY not in sp.setdefault("gpg_keys", []):
                sp["gpg_keys"].append(ELEVATE_KEY)
            changed = True
            self.log.info(f"  {sp['id']}: ELevate-Repo (Leapp-Werkzeuge) wird mitgespiegelt")
        if changed and not self.dry:
            config.save(self.cfg)
        tp = self.cfg["os_profiles"][tid]
        # Repo 2 braucht das Ziel-OS (leer), damit Systeme mit Repo 1 + 2 (Labor) ihre Paketquellen umstellen können
        if not self.dry and self.repo.published_snapshot(tp, PROD) == "" and not tp.get("upgrade_released"):
            try:
                self.repo.publish_empty(tp, PROD)
            except Exception as ex:      # nur vorbereitend – der Sync legt es sonst beim nächsten Mal an
                self.log.warn(f"  {tid}: leerer Stand in Repo 2 nicht veröffentlicht ({ex})")

    # ------------------------------------------------------------ Repo-Sync: Checkmk für das Ziel, Stand merken
    def after_sync(self):
        """Nach dem Spiegeln: Ziel-Stand in Repo 1 merken und die laufenden Checkmk-Versionen fürs Ziel laden."""
        inv = load_state().get("inventory", {})
        ed = self.cfg["checkmk"]["edition"]
        for key, e in list(entries().items()):
            if e.get("status") == "nicht_moeglich" or e.get("status") == "zurueckgezogen":
                continue
            tp = self.cfg["os_profiles"].get(e["to"])
            if not tp:
                continue
            snap = self.repo.current_snapshot(tp, TEST) or self.repo.current_snapshot(tp, PROD)
            vers = sorted({vbase(i.get("checkmk") or "") for n, i in inv.items()
                           if i.get("profile") == e["from"] and i.get("checkmk") and i.get("edition") == ed}
                          - {None}, key=lambda v: vparse(v) or (0,))
            have = {d["version"] for d in self.repo.checkmk_files(tp) if d["edition"] == ed}
            res = dict(e.get("checkmk") or {})
            for v in vers:
                if v in have:
                    res[v] = "ok"
                    continue
                self.log.info(f"Checkmk {v} für {tp['label']} laden (OS-Upgrade)")
                try:
                    res[v] = self.repo.fetch_version(v, [tp]).get(tp["id"], "fehler")
                except Exception as ex:
                    self.log.warn(f"  Checkmk {v} für {tp['id']}: {ex}")
                    res[v] = "fehler"
            labs = self._labs(e["from"])
            lab_v = {vbase((inv.get(t["name"]) or {}).get("checkmk") or "") for t in labs} - {None}
            note = self._note(e, snap, res, labs, lab_v)
            # fehlt eine Version nur für Kunden/Master: Hinweis, der Labortest läuft trotzdem
            miss = sorted((v for v, s in res.items() if s != "ok" and v not in lab_v), key=lambda v: vparse(v) or (0,))
            users = sorted(n for n, i in inv.items() if i.get("profile") == e["from"] and n not in {t["name"] for t in labs}
                           and vbase(i.get("checkmk") or "") in miss)
            hint = (f"Checkmk {', '.join(miss)} gibt es (noch) nicht für {e['to_label']} – "
                    f"{', '.join(users) or 'diese Sites'} vorher auf eine Version bringen, die es für beide gibt"
                    ) if miss else ""
            if not self.dry:
                def fn(d, k=key, snap=snap, res=res, note=note, hint=hint):
                    x = d.get(k)
                    if x:
                        x["snapshot"], x["checkmk"], x["note"] = snap or x.get("snapshot"), res, note
                        x["hint"] = hint
                _upd(fn)

    def _note(self, e, snap, cmk, labs, lab_v):
        """Was den Labortest verhindert (leer = er kann laufen)."""
        if not snap:
            return "Ziel-OS wird beim nächsten Repo-Sync gespiegelt"
        if not labs:
            return f"kein Labor-System mit {e['from_label']} (Menü 2 → l) – sonst nur bewusst ohne Test freigeben"
        miss = sorted(v for v in lab_v if cmk.get(v) != "ok")
        if miss:
            return f"Checkmk {', '.join(miss)} (Labor) gibt es (noch) nicht für {e['to_label']} – Labor-Site vorher " \
                   "auf eine Version bringen, die es für beide gibt"
        return ""

    def _labs(self, pid):
        inv = load_state().get("inventory", {})
        return [t for t in self.upd.labs() if (inv.get(t["name"]) or {}).get("profile") == pid]

    # ------------------------------------------------------------ ein System umstellen
    def _fail(self, name, msg, kind):
        self.log.err(f"{name}: OS-Upgrade: {msg}")
        if kind == PROD:
            record(name, "os_upgrade", False, f"OS-Upgrade: {msg}")
        return False, msg

    def _h(self, t, *args, tunnel=False, timeout=600, read=False):
        cmd = "sudo -n " + HELPER + " " + " ".join(args)
        if read:
            return self.remote.out(t, cmd, timeout=timeout)
        return self.remote.run(t, cmd, tunnel=tunnel, timeout=timeout)

    def preflight(self, t, e, kind):
        """(fehler, info, checkmk-version, edition) – prüft alles, bevor etwas verändert wird."""
        errs, warns, info, prof = self.upd.preflight(t, need_site=bool(t.get("site")))
        for w in warns:
            self.log.warn(f"{t['name']}: {w}")
        if errs:
            return "Vorprüfung: " + "; ".join(errs), info, None, None
        if info.get("profile") != e["from"]:
            return (f"System läuft auf {info.get('label')}, nicht auf {e['from_label']}"), info, None, None
        if not e.get("method"):
            return e.get("reason") or "kein unterstützter Upgrade-Weg", info, None, None
        rc, out = self._h(t, "version", read=True, timeout=30)
        if rc != 0 or not out.strip().splitlines() or not out.strip().splitlines()[-1].isdigit() or \
                int(out.strip().splitlines()[-1]) < HELPER_VERSION:
            return ("Hilfsprogramm für OS-Upgrades fehlt oder ist veraltet – Vorbereitung erneut ausführen "
                    "(Menü 2 → System → 4)"), info, None, None
        need = int(self.oc.get("min_free_mb", 0) or FREE_MB.get(e["method"], 4000))
        rc, out = self.remote.out(t, "df -Pm / | awk 'NR==2{print $4}'")
        if rc == 0 and out.isdigit() and int(out) < need:
            return f"nur {out} MB frei auf / – für das Upgrade mindestens {need} MB", info, None, None
        tp = self.cfg["os_profiles"].get(e["to"])
        if not tp:
            return f"Profil {e['to']} fehlt – Repo-Sync ausführen", info, None, None
        rk = repo_kind(t)
        if kind == PROD and not tp.get("upgrade_released"):
            return f"{e['to_label']} ist noch nicht freigegeben (Repo 2)", info, None, None
        ver, ed = None, None
        if t.get("site"):
            full = info.get("checkmk") or ""
            ver, ed = vbase(full), edition_of_site_version(full)
            if not ver:
                return f"Checkmk-Version der Site {t['site']} unbekannt", info, None, None
            if ed != self.cfg["checkmk"]["edition"]:
                return f"Edition der Site ({ed}) passt nicht zur eingestellten ({self.cfg['checkmk']['edition']})", \
                    info, None, None
            if ver not in self.repo.available_versions(tp, rk):
                where = "Repo 2 (Freigabe)" if rk == PROD else "Repo 1/2"
                return (f"Checkmk {ver} für {e['to_label']} nicht in {where} – zuerst Checkmk auf eine Version "
                        "bringen, die es für beide Betriebssysteme gibt"), info, None, None
            sig_ok, sig_msg = self.repo.verify_for_rollout(tp, ed, ver, rk)
            if not sig_ok:
                return sig_msg, info, None, None
        return None, info, ver, ed

    def run_host(self, t, e, kind=PROD):
        """Ein System auf die neue Major-Version bringen. (True|False, text)"""
        name, site = t["name"], t.get("site")
        self.log.step(f"OS-Upgrade {name}: {e['from_label']} → {e['to_label']}")
        err, info, ver, ed = self.preflight(t, e, kind)
        if err:
            return self._fail(name, err, kind)
        sp, tp, m = self.cfg["os_profiles"][e["from"]], self.cfg["os_profiles"][e["to"]], e["method"]
        steps = []
        # 1) altes OS auf den neuesten Stand (verlangen Debian, Ubuntu und Leapp)
        ok, msg = self.upd.os_update_host(t)
        if ok is not True:
            return self._fail(name, f"OS-Update vorher fehlgeschlagen: {msg}", kind)
        steps.append(f"vorher aktualisiert ({msg})")
        host = t.get("checkmk_host")
        self.api.set_downtime(host, int(self.oc.get("downtime_min", 180)),
                              f"{COMMENT}: OS-Upgrade {e['from_label']} -> {e['to_label']}")
        changed, site_down = False, False
        try:
            # 2) Probelauf – verändert noch nichts (apt/zypper: Paketquellen werden bei Fehler zurückgestellt)
            ok, why = self._probe(t, sp, tp, m, kind)
            if not ok:
                return self._fail(name, f"Probelauf: {why}", kind)
            steps.append("Probelauf ok")
            # 3) Site sichern und stoppen, Checkmk-Paket entfernen (es ist an die OS-Version gebunden)
            if site:
                ck = self.cfg["checkmk"]
                if ck.get("backup", "no-past") != "none":
                    bk = f"~/updatemanager-backups/{site}_{ver}_osupgrade_{stamp()}.tar.gz"
                    self.log.info(f"{name}: Backup der Site -> {bk}")
                    opt = "-N " if ck.get("backup") == "no-past" else ""
                    rc, _ = self.remote.run(t, f"mkdir -p ~/updatemanager-backups && sudo omd backup {opt}{site} - "
                                               f"> {bk}", timeout=3600)
                    if rc:
                        self._undo_probe(t, sp, tp, m)
                        return self._fail(name, "Backup der Site fehlgeschlagen – nichts verändert", kind)
                    steps.append("Site gesichert")
                self.remote.run(t, f"sudo omd stop {site}", timeout=600)
                site_down = True
                rc, _ = self._h(t, "site-hide", site)
                if rc:
                    self._restart_site(t, site)
                    self._undo_probe(t, sp, tp, m)
                    return self._fail(name, "Versions-Link der Site ließ sich nicht beiseitelegen – nichts verändert",
                                      kind)
                pkg = f"check-mk-{ed}-{ver}"
                rc, _ = self.remote.run(t, self._remove_cmd(sp["family"], pkg), timeout=1200)
                if rc:
                    self._h(t, "site-show", site)
                    self._restart_site(t, site)
                    self._undo_probe(t, sp, tp, m)
                    return self._fail(name, f"{pkg} ließ sich nicht entfernen – nichts verändert", kind)
                steps.append(f"{pkg} ({sp['label']}) entfernt")
            changed = True
            # 4) Upgrade
            boot = self.upd._boot_id(t)
            ok, why = self._upgrade(t, sp, tp, m, kind)
            if not ok:
                return self._broken(t, e, kind, f"Upgrade fehlgeschlagen: {why}", ver, ed, steps)
            steps.append("Upgrade durchgelaufen")
            # 5) Neustart (Leapp: Upgrade läuft dabei, danach ein zweiter Neustart) und warten
            self.remote.run(t, "sudo reboot", quiet=True, timeout=30)
            after = self._wait_new_os(t, boot, tp, m)
            if not after:
                return self._broken(t, e, kind, f"nach dem Neustart nicht als {tp['label']} erreichbar "
                                                f"(max. {self.oc.get('reboot_timeout_min', 120)} min gewartet)",
                                    ver, ed, steps)
            steps.append(f"läuft auf {after.get('label') or tp['label']} (Kernel {after.get('kernel')})")
            if m == "leapp":
                rc, _ = self._h(t, "sources", "dnf", sp["id"], tp["id"])
                if rc:
                    return self._broken(t, e, kind, "Paketquellen ließen sich nicht umstellen", ver, ed, steps)
            # 6) Checkmk für das neue OS installieren und Site starten
            if site:
                ok, why = self._checkmk_back(t, tp, ver, ed)
                if not ok:
                    return self._broken(t, e, kind, why, ver, ed, steps)
                site_down = False
                steps.append(f"Checkmk {ver} für {tp['label']} installiert, Site läuft")
                from .labtest import LabTest
                good, checks = LabTest(self.upd)._site_checks(t, ver)
                steps += checks
                if not good:
                    return self._broken(t, e, kind, "Site-Prüfung: " + "; ".join(c for c in checks), ver, ed,
                                        steps, site_ok=True)
            # 7) Nacharbeit: Stand neu erfassen, Paketliste für den Spiegel
            if not self.dry:
                self.upd.detect(t, pending=True)
                try:
                    self.repo.refresh_package_lists(self.remote, [t])
                except Exception:
                    pass
            msg = f"{e['from_label']} → {e['to_label']}: " + "; ".join(steps)
            self.log.ok(f"{name}: OS-Upgrade erfolgreich")
            if kind == PROD:
                record(name, "os_upgrade", True, msg)
            return True, msg
        except Exception as ex:          # nichts darf eine halb umgestellte Site unbemerkt liegen lassen
            if changed or site_down:
                return self._broken(t, e, kind, f"Unerwarteter Fehler: {ex}", ver, ed, steps)
            return self._fail(name, f"Unerwarteter Fehler: {ex}", kind)
        finally:
            self.api.remove_downtimes(host)

    # ------------------------------------------------------------ Bausteine
    @staticmethod
    def _remove_cmd(fam, pkg):
        return {"apt": f"export DEBIAN_FRONTEND=noninteractive; sudo apt-get -q -y remove {pkg}",
                "dnf": f"sudo dnf -y remove {pkg}",
                "zypper": f"sudo zypper --non-interactive remove {pkg}"}[fam]

    APT_OPTS = ("-o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold "
                "-o APT::Get::Always-Include-Phased-Updates=true")

    def _probe(self, t, sp, tp, m, kind):
        """Probelauf. (ok, grund) – bei apt/zypper sind die Paketquellen danach auf dem Ziel (oder zurückgestellt)."""
        if m == "apt":
            rc, out = self._h(t, "sources", "apt", sp["codename"], tp["codename"])
            if rc:
                return False, f"Paketquellen nicht umstellbar ({out.strip()[-120:]})"
            rc, out = self.remote.run(t, "sudo apt-get -q update", tunnel=True, timeout=1800)
            if rc == 0:
                rc, out = self.remote.run(t, f"apt-get -s {self.APT_OPTS} dist-upgrade", tunnel=True, timeout=1800,
                                          quiet=True)
            if rc:
                self._undo_probe(t, sp, tp, m)
                last = [ln for ln in (out or "").splitlines() if ln.startswith(("E:", "W:", " "))][-3:]
                return False, "Paketabhängigkeiten nicht lösbar" + (f" ({' / '.join(last)[:200]})" if last else "")
            n = len(re.findall(r"^Inst ", out or "", re.M))
            self.log.info(f"{t['name']}: Probelauf ok – {n} Pakete würden installiert/aktualisiert")
            return True, ""
        if m == "zypper":
            rc, out = self._h(t, "sources", "zypper", sp["id"], tp["id"])
            if rc:
                return False, "Paketquellen nicht umstellbar"
            rc, out = self.remote.run(t, "sudo zypper --non-interactive refresh && sudo zypper --non-interactive "
                                         "dup --dry-run --auto-agree-with-licenses --allow-vendor-change",
                                      tunnel=True, timeout=1800)
            if rc:
                self._undo_probe(t, sp, tp, m)
                return False, f"zypper dup --dry-run fehlgeschlagen (rc {rc})"
            return True, ""
        # Leapp: Werkzeuge installieren, Ziel-Repos eintragen, Vorab-Prüfung (preupgrade verändert nichts)
        d = sp.get("distro")
        pk = "leapp-upgrade" + (f" {ELEVATE_DATA[d]}" if d in ELEVATE_DATA else "")
        extra = ""
        if d in ELEVATE_DATA:
            port = self.cfg["repo"]["tunnel_port"] if repo_kind(t) == PROD else \
                self.cfg["repo"].get("test_tunnel_port", 3143)
            base = f"http://127.0.0.1:{port}/rpm/{sp['id']}/current/elevate/"
            extra = (f" --repofrompath=umc-elevate,{base} --setopt=umc-elevate.gpgcheck=0 "
                     f"--setopt=umc-elevate.repo_gpgcheck=1 --setopt=umc-elevate.gpgkey="
                     f"file:///etc/pki/rpm-gpg/RPM-GPG-KEY-updatemanager-checkmk"
                     + ("-test" if repo_kind(t) == TEST else ""))
        rc, _ = self.remote.run(t, f"sudo dnf -y{extra} install {pk}", tunnel=True, timeout=1800)
        if rc:
            return False, f"Leapp-Werkzeuge ({pk}) nicht installierbar – im Repo von {sp['label']} vorhanden?"
        rc, _ = self._h(t, "leapp-repos", sp["id"], tp["id"], "test" if kind == TEST else "prod")
        if rc:
            return False, "Ziel-Repos für Leapp nicht eintragbar"
        rc, _ = self._h(t, "leapp", "preupgrade", LEAPP_FLAVOR[d], tunnel=True, timeout=3600)
        _, rep = self._h(t, "leapp-report", read=True, timeout=60)
        blockers = [ln[9:] for ln in (rep or "").splitlines() if ln.startswith("BLOCKER: ")]
        if blockers:
            return False, "Leapp meldet Blocker: " + "; ".join(blockers[:5]) + \
                " (Bericht: /var/log/leapp/leapp-report.txt)"
        if rc:
            return False, f"leapp preupgrade fehlgeschlagen (rc {rc}) – /var/log/leapp/leapp-preupgrade.log"
        return True, ""

    def _undo_probe(self, t, sp, tp, m):
        """Paketquellen wieder aufs alte OS (nur apt/zypper; Leapp hat nichts umgestellt)."""
        if m == "apt":
            self._h(t, "sources", "apt", tp["codename"], sp["codename"])
            self.remote.run(t, "sudo apt-get -q update", tunnel=True, timeout=1800, quiet=True)
        elif m == "zypper":
            self._h(t, "sources", "zypper", tp["id"], sp["id"])

    def _upgrade(self, t, sp, tp, m, kind):
        if m == "apt":
            base = f"export DEBIAN_FRONTEND=noninteractive; sudo apt-get -q -y {self.APT_OPTS}"
            rc, out = self.remote.run(t, f"{base} upgrade --without-new-pkgs && {base} dist-upgrade",
                                      tunnel=True, timeout=4 * 3600)
            if rc:
                self.log.warn(f"{t['name']}: dist-upgrade rc {rc} – setze abgebrochene Installation fort")
                self._h(t, "dpkg-repair", timeout=3600)
                rc, out = self.remote.run(t, f"{base} -f install && {base} dist-upgrade", tunnel=True,
                                          timeout=4 * 3600)
            return rc == 0, f"apt rc {rc}"
        if m == "zypper":
            rc, _ = self.remote.run(t, "sudo zypper --non-interactive dup --auto-agree-with-licenses "
                                       "--allow-vendor-change", tunnel=True, timeout=4 * 3600)
            return rc == 0, f"zypper rc {rc}"
        rc, _ = self._h(t, "leapp", "upgrade", LEAPP_FLAVOR[sp["distro"]], tunnel=True, timeout=4 * 3600)
        if rc:
            _, rep = self._h(t, "leapp-report", read=True, timeout=60)
            blockers = [ln[9:] for ln in (rep or "").splitlines() if ln.startswith("BLOCKER: ")]
            return False, "leapp upgrade: " + ("; ".join(blockers[:5]) if blockers else f"rc {rc}")
        return True, ""

    def _wait_new_os(self, t, old_boot, tp, m):
        """Nach dem Neustart: warten, bis das System mit dem neuen OS antwortet. Liefert die Erfassung oder None."""
        if self.dry:
            return {"label": tp["label"], "profile": tp["id"]}
        deadline = time.time() + int(self.oc.get("reboot_timeout_min", 120)) * 60
        time.sleep(30)
        while time.time() < deadline:
            b = self.upd._boot_id(t)
            if b and b != old_boot:
                info = self.upd.detect(t)
                if info and info.get("profile") == tp["id"]:
                    return info
                if info and m != "leapp":          # apt/zypper: nur ein Neustart – das war's
                    return None
            time.sleep(20)
        return None

    def _restart_site(self, t, site):
        self.remote.run(t, f"sudo omd start {site}", timeout=600)

    def _checkmk_back(self, t, prof, ver, ed):
        site = t["site"]
        ad = adapter(prof["family"])
        pkg = f"check-mk-{ed}-{ver}"
        rc, _ = self.remote.run(t, ad["install"].format(pkg=pkg), tunnel=True, timeout=3600)
        if rc:
            return False, f"{pkg} für {prof['label']} nicht installierbar"
        rc, _ = self._h(t, "site-show", site)
        if rc:
            return False, "Versions-Link der Site ließ sich nicht zurückholen"
        self.remote.run(t, f"sudo omd start {site}", timeout=900)
        if not self.upd._wait_site(t):
            return False, f"Site {site} startet nicht"
        return True, ""

    def _broken(self, t, e, kind, why, ver, ed, steps, site_ok=False):
        """Fehler nach einer Veränderung: Site so gut es geht wieder starten, laut melden."""
        name, site = t["name"], t.get("site")
        if site and not site_ok and not self.dry:
            info = self.upd.detect(t)
            prof = self.cfg["os_profiles"].get((info or {}).get("profile")) if info else None
            if prof and ver:
                if prof["id"] == e["from"] and e.get("method") in ("apt", "zypper"):
                    self._undo_probe(t, self.cfg["os_profiles"][e["from"]], self.cfg["os_profiles"][e["to"]],
                                     e["method"])
                ok, w2 = self._checkmk_back(t, prof, ver, ed)
                why += " – Site wieder gestartet" if ok else f" – Site läuft NICHT ({w2})"
            else:
                why += " – System nicht erreichbar, Site läuft nicht"
        why += ". Handarbeit nötig (Log, ggf. Snapshot/Backup zurückspielen)."
        self.log.err(f"{name}: OS-Upgrade: {why}")
        if kind == PROD:
            record(name, "os_upgrade", False, f"OS-Upgrade: {why}", steps=steps)
        return False, why

    # ------------------------------------------------------------ Labortest
    def labtest(self, key, notify=True):
        """Upgrade auf EINEM Labor-System mit dem alten OS testen (bevorzugt mit Site). True/False/None."""
        e = find(key)
        if not e:
            self.log.err(f"Unbekannter Upgrade-Weg: {key}")
            return None
        if e.get("status") == "nicht_moeglich":
            self.log.warn(f"{e['from_label']} → {e['to_label']}: {e.get('reason')}")
            return None
        title = f"OS-Upgrade {e['from_label']} → {e['to_label']}"
        labs = sorted(self._labs(e["from"]), key=lambda t: not t.get("site"))
        if not labs:
            self.log.warn(f"Labortest {title}: kein Labor-System mit {e['from_label']}")
            return None
        t = labs[0]
        self.log.step(f"Labortest {title} auf {t['name']}")
        self._set(e["key"], status="im_test", event=("im_test", f"Labortest auf {t['name']}", "labortest"))
        ok, msg = self.upd._safe(lambda tt: self.run_host(tt, e, TEST), t)
        res = {"time": now().isoformat(timespec="seconds"), "by": "labortest", "ok": bool(ok), "comment": msg,
               "systems": [t["name"]], "log": str(self.log.path or "")}
        tp = self.cfg["os_profiles"].get(e["to"])
        snap = self.repo.current_snapshot(tp, TEST) if tp else None
        self._set(e["key"], status="test_ok" if ok else "test_fehler", test=res, snapshot=snap or e.get("snapshot"),
                  event=("test_ok" if ok else "test_fehler", msg[:300], "labortest"))
        if ok and tp and snap:
            from .release import Releases, register_os, data as rdata
            if snap not in rdata()["os"].get(tp["id"], {}):
                register_os(self.repo, tp["id"], snap)
            Releases(self.repo).set_test(tp["id"], snap, True, by="labortest", systems=[t["name"]],
                                         comment=f"mit dem OS-Upgrade im Labor installiert ({t['name']})")
        if notify and self.cfg["notify"].get("test_results", True):
            rest = [x["name"] for x in self._labs(e["from"]) if x["name"] != t["name"]]
            lines = [f"**{t['name']}**: {msg}",
                     ("Nächster Schritt: Bereit für deine Prüfung im Labor und die Freigabe (Menü f → u)."
                      if ok else "Nächster Schritt: Ursache im Log prüfen, Labor reparieren und erneut testen."),
                     f"{t['name']} läuft jetzt auf {e['to_label']}." if ok else ""]
            if ok and not rest:
                lines.append(f"Hinweis: Für Tests von {e['from_label']} gibt es jetzt kein Labor-System mehr "
                             "(Snapshot zurückspielen oder zweites Labor anlegen).")
            self._send(("Labor: technische Prüfung bestanden – " if ok else "Labor: technische Prüfung "
                        "fehlgeschlagen – ") + title, "ok" if ok else "error", [x for x in lines if x])
        return bool(ok)

    def run_open_labtests(self):
        """Nach dem Repo-Sync: neue Upgrade-Wege automatisch im Labor testen (labtest.os_upgrade)."""
        lt = self.cfg["labtest"]
        if not (lt.get("auto", True) and lt.get("os_upgrade", True)):
            return True
        ok = True
        for e in list(entries().values()):
            if e.get("status") != "neu" or e.get("note") or not e.get("snapshot"):
                continue
            r = self.labtest(e["key"])
            ok = ok and r is not False
        return ok

    def set_test(self, key, ok, comment="", by=None):
        e = find(key)
        if not e or e.get("status") == "nicht_moeglich":
            self.log.err(f"Unbekannter oder nicht möglicher Upgrade-Weg: {key}")
            return False
        res = {"time": now().isoformat(timespec="seconds"), "by": by or _who(), "ok": bool(ok), "comment": comment,
               "systems": [], "log": ""}
        st = e["status"] if e["status"] not in OPEN else ("test_ok" if ok else "test_fehler")
        self._set(e["key"], status=st, test=res, event=("test_ok" if ok else "test_fehler", comment, res["by"]))
        self.log.ok(f"Testergebnis eingetragen: {e['from_label']} → {e['to_label']}: {'ok' if ok else 'Fehler'}")
        return True

    # ------------------------------------------------------------ Freigabe
    def candidates(self, e):
        """Systeme, die für diesen Upgrade-Weg infrage kommen (Kunden, Master zuletzt)."""
        return systems_on(self.cfg, e["from"])

    def release(self, key, systems=None, by=None, comment="", allow_untested=False):
        """Ziel-OS nach Repo 2 und die Systeme fürs Wartungsfenster vormerken. systems=None: alle infrage kommenden."""
        from . import config
        from .release import Releases
        e = find(key)
        if not e:
            self.log.err(f"Unbekannter Upgrade-Weg: {key}")
            return False
        if e.get("status") == "nicht_moeglich":
            self.log.err(f"{e['from_label']} → {e['to_label']}: {e.get('reason')}")
            return False
        tested = e.get("status") == "test_ok" or (e.get("status") == "freigegeben" and (e.get("test") or {}).get("ok"))
        if not tested and not allow_untested:
            self.log.err(f"{e['from_label']} → {e['to_label']}: kein bestandener Labortest "
                         f"({STATUS.get(e.get('status'), '?')}). Ohne Test nur bewusst freigeben (--ohne-test).")
            return False
        cands = self.candidates(e)
        systems = cands if systems is None else list(systems)
        bad = [s for s in systems if s not in cands]
        if bad:
            self.log.err(f"Nicht auf {e['from_label']}: {', '.join(bad)}")
            return False
        tp = self.cfg["os_profiles"].get(e["to"])
        if not tp:
            self.log.err(f"Profil {e['to']} fehlt – Repo-Sync ausführen")
            return False
        by = by or _who()
        self.log.step(f"Freigabe OS-Upgrade {e['from_label']} → {e['to_label']}"
                      + (f" für {', '.join(systems)}" if systems else ""))
        rel = Releases(self.repo)
        cur2 = self.repo.current_snapshot(tp, PROD)
        snap = e.get("snapshot") if (e.get("test") or {}).get("ok") else None
        snap = snap or self.repo.current_snapshot(tp, TEST) or cur2
        if not snap:
            self.log.err(f"{tp['id']}: kein Stand des Ziel-OS vorhanden – Repo-Sync ausführen")
            return False
        if not cur2:                  # Repo 2 hat das neue OS noch nicht: den getesteten Stand übernehmen
            if not rel.release_os(tp["id"], snap, by=by, mode="os_upgrade", allow_untested=True,
                                  comment=f"mit dem OS-Upgrade {e['from_label']} → {e['to_label']}"):
                return False
        else:                         # schon da (z. B. weitere Systeme): Stände des neuen OS laufen normal
            snap = cur2
        if not self.dry:
            tp["upgrade_released"] = True
            config.save(self.cfg)
        self.repo.ensure_checkmk_repo(tp, PROD)
        stamp_ = now().isoformat(timespec="seconds")
        r = {"time": stamp_, "by": by, "comment": comment, "tested": bool(tested), "snapshot": snap}

        def fn(d):
            x = d.get(e["key"])
            if not x:
                return
            x["status"] = "freigegeben"
            x["release"] = r
            sy = x.setdefault("systems", {})
            for s in systems:
                if (sy.get(s) or {}).get("status") != "fertig":
                    sy[s] = {"status": "freigegeben", "time": stamp_, "by": by}
            _hist(x, "freigegeben", (", ".join(systems) or "keine Systeme") + (f" – {comment}" if comment else ""),
                  by)
        if not self.dry:
            _upd(fn)
        self.log.ok(f"OS-Upgrade freigegeben – {', '.join(systems) or 'noch keine Systeme'} im nächsten Wartungsfenster")
        self._protocol(e["key"])
        self._send(f"Freigegeben: OS-Upgrade {e['from_label']} → {e['to_label']}", "ok", [
            "Systeme: " + (", ".join(systems) or "keine"),
            f"Freigabe durch {by}" + (f" – {comment}" if comment else ""),
            "Test: " + ("bestanden" if tested else "**ohne Labortest**"),
            "Im nächsten Wartungsfenster nacheinander, der Master zuletzt."])
        return True

    def revoke(self, key, systems=None, by=None, comment=""):
        """Vormerkung zurückziehen (noch nicht umgestellte Systeme). Bereits umgestellte bleiben, wie sie sind."""
        e = find(key)
        if not e or e.get("status") != "freigegeben":
            self.log.err(f"{key}: nichts freigegeben")
            return False
        by = by or _who()
        sy = e.get("systems") or {}
        todo = [n for n, x in sy.items() if x.get("status") == "freigegeben" and (systems is None or n in systems)]
        stamp_ = now().isoformat(timespec="seconds")

        def fn(d):
            x = d.get(e["key"])
            if not x:
                return
            for n in todo:
                x["systems"][n] = {"status": "zurueckgezogen", "time": stamp_, "by": by}
            if not any(v.get("status") in ("freigegeben", "fertig", "fehler") for v in x["systems"].values()):
                x["status"] = "zurueckgezogen"
            _hist(x, "zurueckgezogen", (", ".join(todo) or "–") + (f" – {comment}" if comment else ""), by)
        if not self.dry:
            _upd(fn)
        self.log.ok(f"OS-Upgrade zurückgezogen für {', '.join(todo) or 'niemanden'}")
        self._send(f"Freigabe zurückgezogen: OS-Upgrade {e['from_label']} → {e['to_label']}", "warn",
                   [f"Systeme: {', '.join(todo) or '–'}", f"durch {by}" + (f" – {comment}" if comment else "")])
        return True

    # ------------------------------------------------------------ Wartungsfenster
    def pending(self, only=None):
        """[(system, eintrag)] freigegeben und noch auf dem alten OS – Kunden in Konfig-Reihenfolge, Master zuletzt."""
        inv = load_state().get("inventory", {})
        res = []
        for t in production_targets(self.cfg):
            if only and t["name"] not in only:
                continue
            for e in entries().values():
                x = (e.get("systems") or {}).get(t["name"]) or {}
                if e.get("status") == "freigegeben" and x.get("status") == "freigegeben" and \
                        (inv.get(t["name"]) or {}).get("profile") == e["from"]:
                    res.append((t, e))
                    break
        return res

    def run_window(self, only=None, manual=False):
        """Freigegebene Systeme nacheinander umstellen. Beim ersten Fehler ist Schluss; der Master nur, wenn
        vorher kein Kunde gescheitert ist. manual: von Hand gestartet (gilt auch bei os_upgrade.enabled = aus)."""
        if not manual and not self.oc.get("enabled", True):
            return True
        todo = self.pending(only)
        if not todo:
            return True
        self.log.step(f"OS-Upgrades ({len(todo)} System(e), nacheinander)")
        results, failed = {}, False
        limit = int(self.oc.get("max_per_window", 0) or 0)
        done = 0
        mname = self.cfg["master"].get("name")
        for t, e in todo:
            n = t["name"]
            if failed:
                results[n] = (None, "nicht begonnen – vorher ist ein OS-Upgrade fehlgeschlagen")
                continue
            if limit and done >= limit:
                results[n] = (None, f"nicht begonnen – höchstens {limit} je Wartungsfenster")
                continue
            if not self._time_ok(n):
                results[n] = (None, "nicht begonnen (Wartungsfenster reicht nicht mehr)")
                continue
            if n == mname and any(r[0] is False for r in results.values()):
                results[n] = (None, "nicht begonnen – ein Kunde ist fehlgeschlagen")
                continue
            self._sys(e["key"], n, "laeuft")
            ok, msg = self.upd._safe(lambda tt: self.run_host(tt, e, PROD), t)
            results[n] = (ok, msg)
            self._sys(e["key"], n, "fertig" if ok else "fehler", msg)
            self._send(f"OS-Upgrade {'erfolgreich' if ok else 'FEHLGESCHLAGEN'}: {n}", "ok" if ok else "error",
                       [f"{e['from_label']} → {e['to_label']}", msg[:900]])
            done += 1
            if ok is False:
                failed = True
        self.upd.summary("OS-Upgrade", results)
        return all(r[0] is not False for r in results.values())

    def _time_ok(self, name):
        if not self.upd.enforce_window:
            return True
        from .common import window_info
        inside, left = window_info(self.cfg["schedule"])
        need = int(self.oc.get("min_minutes_left", 90))
        if inside and left >= need:
            return True
        self.log.warn(f"{name}: OS-Upgrade nicht begonnen – nur noch {int(left)} min im Wartungsfenster "
                      f"(nötig: {need})")
        return False

    # ------------------------------------------------------------ Hilfen
    def _set(self, key, event=None, **fields):
        if self.dry:
            return

        def fn(d):
            x = d.get(key)
            if not x:
                return
            x.update(fields)
            if event:
                _hist(x, *event)
        _upd(fn)

    def _sys(self, key, name, status, msg=""):
        if self.dry:
            return

        def fn(d):
            x = d.get(key)
            if x:
                x.setdefault("systems", {})[name] = {"status": status, "time": now().isoformat(timespec="seconds"),
                                                     "msg": msg[:500]}
        _upd(fn)

    def _send(self, title, level, lines):
        try:
            from .notify import Notifier
            nt = Notifier(self.cfg, self.log, self.dry)
            if nt.enabled:
                nt.send(title, level, lines)
        except Exception as ex:
            self.log.warn(f"Teams-Benachrichtigung fehlgeschlagen: {ex}")

    def _protocol(self, key):
        """Signiertes Freigabe-Protokoll in Repo 2 (freigaben/osupgrade-<quelle>-<ziel>.json)."""
        if self.dry:
            return
        try:
            import json
            from . import keys
            dd = self.repo.pub(PROD) / "freigaben"
            dd.mkdir(parents=True, exist_ok=True)
            f = dd / f"osupgrade-{key.replace('>', '-to-')}.json"
            f.write_text(json.dumps(entries().get(key), indent=2, ensure_ascii=False) + "\n")
            keys.sign_file(self.cfg, PROD, f, self.log)
        except Exception as ex:
            self.log.warn(f"Freigabe-Protokoll nicht geschrieben: {ex}")


def overview(cfg):
    """Für Menü und Weboberfläche: [{key, from, to, from_label, to_label, method, status, status_text, text,
    systems: [{name, status, text}], candidates, labs, test, release}] – offene zuerst."""
    st = load_state()
    inv = st.get("inventory", {})
    labs = [t["name"] for t in cfg.get("lab_systems", []) if t.get("enabled", True)]
    res = []
    for e in entries().values():
        cands = systems_on(cfg, e["from"])
        sy = e.get("systems") or {}
        rows = [{"name": n, "status": (sy.get(n) or {}).get("status", ""),
                 "text": SYS_STATUS.get((sy.get(n) or {}).get("status"), "nicht freigegeben"),
                 "msg": (sy.get(n) or {}).get("msg", "")} for n in cands]
        rows += [{"name": n, "status": x.get("status"), "text": SYS_STATUS.get(x.get("status"), ""),
                  "msg": x.get("msg", "")} for n, x in sy.items() if n not in cands]
        res.append({"key": e["key"], "from": e["from"], "to": e["to"], "from_label": e.get("from_label"),
                    "to_label": e.get("to_label"), "method": METHOD_TEXT.get(e.get("method"), "von Hand"),
                    "status": e.get("status"), "status_text": STATUS.get(e.get("status"), e.get("status")),
                    "text": text(cfg, e), "systems": rows, "candidates": cands,
                    "labs": [n for n in labs if (inv.get(n) or {}).get("profile") == e["from"]],
                    "test": e.get("test"), "release": e.get("release"), "checkmk": e.get("checkmk") or {},
                    "snapshot": e.get("snapshot"), "history": (e.get("history") or [])[-8:]})
    order = {"test_ok": 0, "test_fehler": 1, "im_test": 2, "neu": 3, "freigegeben": 4, "nicht_moeglich": 5,
             "zurueckgezogen": 6}
    return sorted(res, key=lambda x: (order.get(x["status"], 9), x["key"]))


def pending_count(cfg):
    inv = load_state().get("inventory", {})
    n = 0
    for e in entries().values():
        if e.get("status") != "freigegeben":
            continue
        n += sum(1 for s, x in (e.get("systems") or {}).items()
                 if x.get("status") == "freigegeben" and (inv.get(s) or {}).get("profile") == e["from"])
    return n
