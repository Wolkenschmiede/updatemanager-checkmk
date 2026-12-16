"""Tests OS-Major-Upgrades: Upgrade-Wege, Hilfsprogramm, Ablauf je System, Labortest, Freigabe, Wartungsfenster."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests import HOME_DIR  # noqa: F401
from tests.test_labtest import base_cfg, inv, reset_state

from umc import osupgrade
from umc.common import Log, load_state, update_state
from umc.keys import PROD, TEST

ED = "community"
KEY = "ubuntu-noble>ubuntu-resolute"


def resolute():
    return {"id": "ubuntu-resolute", "family": "apt", "distro": "ubuntu", "version": "26.04", "codename": "resolute",
            "label": "Ubuntu 26.04 LTS", "cmk_tag": "resolute", "enabled": True, "mirrors": [], "repos": [],
            "upgrade_from": "ubuntu-noble", "upgrade_released": False}


class FakeRemote:
    """Simuliert ein System: merkt sich alle Befehle; nach 'sudo reboot' läuft es mit dem neuen OS."""
    def __init__(self, after="ubuntu-resolute"):
        self.cmds, self.fail, self.helper = [], {}, "1"
        self.state = {"boot": "b1", "profile": "ubuntu-noble", "after": after, "report": ""}

    def run(self, t, cmd, tunnel=False, mutating=True, quiet=False, timeout=None):
        self.cmds.append(cmd)
        for k, rc in self.fail.items():
            if k in cmd:
                return rc, "E: Abhängigkeiten nicht erfüllbar"
        if "apt-get -s" in cmd:
            return 0, "Inst libc6 (2.41)\nInst openssl (3.5)\nRemv check-mk-community-2.5.0p24"
        if cmd == "sudo reboot":
            self.state.update(boot="b2", profile=self.state["after"])
        return 0, ""

    def out(self, t, cmd, tunnel=False, timeout=60):
        self.cmds.append(cmd)
        if "updatemanager-osupgrade version" in cmd:
            return (0, self.helper) if self.helper else (1, "sudo: a password is required")
        if cmd.startswith("df -Pm"):
            return 0, "20000"
        if "leapp-report" in cmd:
            return 0, self.state["report"]
        return 0, ""

    def idx(self, part):
        for i, c in enumerate(self.cmds):
            if part in c:
                return i
        raise AssertionError(f"Befehl fehlt: {part}\n" + "\n".join(self.cmds))


class FakeApi:
    def set_downtime(self, *a):
        pass

    def remove_downtimes(self, *a):
        pass


class FakeRepo:
    def __init__(self, cfg):
        self.cfg, self.dry, self.log = cfg, False, Log(echo=False)
        self.versions, self.empty = ["2.5.0p24"], []
        self.dir = Path(tempfile.mkdtemp(prefix="umc-osu-pub-"))

    def available_versions(self, p, kind=PROD):
        return list(self.versions)

    def verify_for_rollout(self, p, ed, ver, kind=PROD):
        return True, ""

    def current_snapshot(self, p, kind=PROD):
        return f"pub-{p['id']}-20261216-050000" if kind == TEST else None

    def published_snapshot(self, p, kind=PROD):
        return ""

    def publish_empty(self, p, kind=TEST):
        self.empty.append((p["id"], kind))
        return True

    def refresh_package_lists(self, remote, targets):
        return True

    def ensure_checkmk_repo(self, p, kind=None):
        return True

    def checkmk_files(self, p):
        return []

    def fetch_version(self, v, profiles):
        return {profiles[0]["id"]: "ok"}

    def pub(self, kind=PROD):
        return self.dir


class FakeUpd:
    LABELS = {"ubuntu-noble": "Ubuntu 24.04", "ubuntu-resolute": "Ubuntu 26.04 LTS", "almalinux-9": "AlmaLinux 9",
              "almalinux-10": "AlmaLinux 10"}

    def __init__(self, cfg, remote):
        self.cfg, self.remote, self.repo, self.api = cfg, remote, FakeRepo(cfg), FakeApi()
        self.log, self.dry, self.enforce_window, self.reports = Log(echo=False), False, False, []
        self.os_updates = []

    def labs(self, only=None):
        return [dict(t, role="labor") for t in self.cfg["lab_systems"] if t.get("enabled", True)]

    def _info(self):
        p = self.remote.state["profile"]
        fam = self.cfg["os_profiles"][p]["family"]
        return {"profile": p, "label": self.LABELS.get(p, p), "checkmk": f"2.5.0p24.{ED}", "family": fam,
                "kernel": "7.0"}

    def preflight(self, t, need_site=False):
        info = self._info()
        return [], [], info, self.cfg["os_profiles"][info["profile"]]

    def os_update_host(self, t):
        self.os_updates.append(t["name"])
        return True, "3 Pakete aktualisiert"

    def _boot_id(self, t):
        return self.remote.state["boot"]

    def detect(self, t, pending=False):
        return self._info()

    def _wait_site(self, t):
        return True

    def summary(self, title, results):
        self.reports.append((title, dict(results)))

    def _safe(self, fn, t, *args):
        try:
            return fn(t, *args)
        except Exception as e:  # wie Updater._safe
            return False, f"Unerwarteter Fehler: {e}"


def setup_cfg():
    cfg = base_cfg()
    cfg["os_profiles"]["ubuntu-noble"].update(version="24.04", cmk_tag="noble")
    cfg["customers"].append(dict(cfg["customers"][0], name="kunde_b", host="10.0.0.3", site="kunde_b"))
    return cfg


class PathTest(unittest.TestCase):
    def test_next_major_is_one_step(self):
        self.assertEqual(osupgrade.next_major("ubuntu", "22.04"), "24.04")     # LTS zu LTS, nie überspringen
        self.assertEqual(osupgrade.next_major("ubuntu", "24.04"), "26.04")
        self.assertEqual(osupgrade.next_major("debian", "12"), "13")
        self.assertEqual(osupgrade.next_major("almalinux", "9.6"), "10")
        self.assertEqual(osupgrade.next_major("opensuse-leap", "15.6"), "16.0")

    def test_methods_and_reasons(self):
        def path(pid, distro, ver):
            return osupgrade.path_for({"id": pid, "distro": distro, "version": ver}, "99")
        p = path("ubuntu-noble", "ubuntu", "24.04")
        self.assertEqual((p["to"], p["method"], p["reason"]), ("ubuntu-resolute", "apt", ""))
        p = path("debian-bookworm", "debian", "12")
        self.assertEqual((p["to"], p["method"]), ("debian-trixie", "apt"))
        for pid, d, v, m in (("rhel-9", "rhel", "9.6", "leapp"), ("almalinux-9", "almalinux", "9.6", "leapp"),
                             ("ol-9", "ol", "9.6", "leapp"), ("opensuse-leap-15.6", "opensuse-leap", "15.6", "zypper")):
            self.assertEqual(path(pid, d, v)["method"], m, pid)
        for pid, d, v in (("rocky-9", "rocky", "9.5"), ("sles-15.7", "sles", "15.7")):
            p = path(pid, d, v)
            self.assertIsNone(p["method"])
            self.assertTrue(p["reason"])
        p = path("ubuntu-noble", "ubuntu", "24.04")
        self.assertEqual(osupgrade.path_for({"id": "ubuntu-jammy", "distro": "ubuntu", "version": "22.04"},
                                            "24.04")["to"], "ubuntu-noble")
        self.assertEqual(p["osr"]["VERSION_CODENAME"], "resolute")


@unittest.skipUnless(shutil.which("bash"), "bash fehlt")
class HelperTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="umc-osu-root-"))
        self.bin = self.root / "helper"
        self.bin.write_text(osupgrade.HELPER_SCRIPT)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def h(self, *args):
        env = dict(os.environ, UMC_OSUP_ROOT=str(self.root))
        r = subprocess.run(["bash", str(self.bin), *args], env=env, capture_output=True, text=True)
        return r.returncode, r.stdout + r.stderr

    def test_syntax_and_version(self):
        self.assertEqual(subprocess.run(["bash", "-n", str(self.bin)]).returncode, 0)
        self.assertEqual(self.h("version"), (0, "1\n"))
        rc, out = self.h("rm", "-rf", "/")
        self.assertEqual(rc, 2)
        self.assertIn("unbekannte Aktion", out)

    def test_sources_apt(self):
        f = self.root / "etc/apt/sources.list.d/updatemanager.sources"
        f.parent.mkdir(parents=True)
        f.write_text("Types: deb\nURIs: http://127.0.0.1:3142/ubuntu\nSuites: noble\n\nTypes: deb\n"
                     "URIs: http://127.0.0.1:3142/checkmk\nSuites: noble\n")
        self.assertEqual(self.h("sources", "apt", "noble", "resolute")[0], 0)
        self.assertEqual(f.read_text().count("Suites: resolute"), 2)
        self.assertNotIn("noble", f.read_text())
        self.assertIn("Suites: noble", (self.root / "root/updatemanager-backup-sources/updatemanager.sources.noble")
                      .read_text())
        self.assertEqual(self.h("sources", "apt", "resolute", "noble")[0], 0)      # zurück
        self.assertEqual(f.read_text().count("Suites: noble"), 2)
        self.assertEqual(self.h("sources", "apt", "noble;rm", "x")[0], 2)          # nur einfache Namen

    def test_sources_dnf_and_leapp_repos(self):
        d = self.root / "etc/yum.repos.d"
        d.mkdir(parents=True)
        (d / "updatemanager-checkmk.repo").write_text(
            "[umc-baseos]\nname=x\nbaseurl=http://127.0.0.1:3142/rpm/almalinux-9/current/baseos/\nenabled=1\n"
            "skip_if_unavailable=False\ngpgcheck=1\nrepo_gpgcheck=1\n"
            "gpgkey=file:///etc/pki/rpm-gpg/RPM-GPG-KEY-AlmaLinux-9 file:///etc/pki/rpm-gpg/RPM-GPG-KEY-updatemanager-checkmk\n\n"
            "[umc-checkmk]\nname=c\nbaseurl=http://127.0.0.1:3142/rpm/almalinux-9/checkmk/\nenabled=1\n\n"
            "[umc-elevate]\nname=e\nbaseurl=http://127.0.0.1:3142/rpm/almalinux-9/current/elevate/\nenabled=1\n\n"
            "[umc-test-baseos]\nname=t\nbaseurl=http://127.0.0.1:3143/rpm/almalinux-9/current/baseos/\nenabled=1\n")
        rc, out = self.h("leapp-repos", "almalinux-9", "almalinux-10", "prod")
        self.assertEqual(rc, 0, out)
        lr = (self.root / "etc/leapp/files/leapp_upgrade_repositories.repo").read_text()
        self.assertIn("[umc-target-baseos]", lr)
        self.assertIn("http://127.0.0.1:3142/rpm/almalinux-10/current/baseos/", lr)
        self.assertNotIn("checkmk", lr.split("name=")[0] + "".join(lr.split("\n")[2:]))   # kein Checkmk-Repo
        self.assertNotIn("3143", lr)
        self.assertNotIn("gpgkey", lr)
        self.assertNotIn("elevate", lr)
        rc, _ = self.h("leapp-repos", "almalinux-9", "almalinux-10", "test")
        lr = (self.root / "etc/leapp/files/leapp_upgrade_repositories.repo").read_text()
        self.assertIn("3143/rpm/almalinux-10/current/baseos/", lr)
        self.assertEqual(self.h("sources", "dnf", "almalinux-9", "almalinux-10")[0], 0)
        txt = (d / "updatemanager-checkmk.repo").read_text()
        self.assertIn("/rpm/almalinux-10/checkmk/", txt)
        self.assertIn("RPM-GPG-KEY-AlmaLinux-10 file:///etc/pki/rpm-gpg/RPM-GPG-KEY-updatemanager-checkmk", txt)
        self.assertIn("[umc-elevate]\nname=e\nbaseurl=http://127.0.0.1:3142/rpm/almalinux-10/current/elevate/\nenabled=0", txt)
        self.assertIn("[umc-baseos]\nname=x\nbaseurl=http://127.0.0.1:3142/rpm/almalinux-10/current/baseos/\nenabled=1", txt)

    def test_site_link_and_leapp_report(self):
        s = self.root / "opt/omd/sites/kunde_a"
        s.mkdir(parents=True)
        (s / "version").symlink_to("../../versions/2.5.0p24.community")
        self.assertEqual(self.h("site-hide", "kunde_a")[0], 0)
        self.assertTrue((s / "_version").is_symlink() and not (s / "version").exists())
        self.assertEqual(self.h("site-show", "kunde_a")[0], 0)
        self.assertTrue((s / "version").is_symlink())
        self.assertEqual(self.h("site-hide", "../etc")[0], 2)
        rep = self.root / "var/log/leapp/leapp-report.txt"
        rep.parent.mkdir(parents=True)
        rep.write_text("Risk Factor: high (inhibitor)\nTitle: Missing required answers in the answer file\n"
                       "Summary: x\n\nRisk Factor: low\nTitle: Harmlos\n")
        rc, out = self.h("leapp-report")
        self.assertEqual(out.strip(), "BLOCKER: Missing required answers in the answer file")

    def test_prepare_template_installs_helper(self):
        from umc import setup
        t = setup.PREP_TEMPLATE
        self.assertIn("@@OSUP_HELPER@@", t)
        self.assertIn("/usr/sbin/reboot, /usr/local/sbin/updatemanager-osupgrade", t)
        txt = t.replace("@@OSUP_HELPER@@", osupgrade.HELPER_SCRIPT.rstrip("\n"))
        txt = txt.replace("@@RPM_CASES@@", '  rocky-9) REPOS="baseos" ;;')
        txt = __import__("re").sub(r"@@[A-Z0-9_]+@@", "x", txt)
        f = self.root / "prep.sh"
        f.write_text(txt)
        self.assertEqual(subprocess.run(["bash", "-n", str(f)]).returncode, 0)
        body = txt.split("<<'OSUPGRADE'\n", 1)[1].split("\nOSUPGRADE\n", 1)[0]
        self.assertEqual(body, osupgrade.HELPER_SCRIPT.rstrip("\n"))


class FlowTest(unittest.TestCase):
    def setUp(self):
        reset_state()
        self.cfg = setup_cfg()
        self.cfg["os_profiles"]["ubuntu-resolute"] = resolute()
        for n in ("kunde_a", "kunde_b", "zentrale", "labor1"):
            inv(n, "2.5.0p24", os_version="24.04")
        self.remote = FakeRemote()
        self.upd = FakeUpd(self.cfg, self.remote)
        self.osu = osupgrade.OsUpgrade(self.upd)
        self._sleep, osupgrade.time.sleep = osupgrade.time.sleep, lambda s: None
        from umc import labtest
        self._checks = labtest.LabTest._site_checks
        labtest.LabTest._site_checks = lambda self, t, ver: (True, ["alle Dienste der Site laufen"])
        e = {"key": KEY, "from": "ubuntu-noble", "to": "ubuntu-resolute", "from_label": "Ubuntu 24.04",
             "to_label": "Ubuntu 26.04 LTS", "method": "apt", "reason": "", "found": "2026-12-16T05:00:00+01:00",
             "status": "neu", "systems": {}, "checkmk": {"2.5.0p24": "ok"}, "test": None, "release": None,
             "snapshot": "pub-ubuntu-resolute-20261216-050000", "note": ""}
        update_state(lambda s: s.setdefault("freigaben", {}).setdefault("upgrade", {}).update({KEY: e}))

    def tearDown(self):
        osupgrade.time.sleep = self._sleep
        from umc import labtest
        labtest.LabTest._site_checks = self._checks

    def entry(self):
        return osupgrade.entries()[KEY]

    def target(self, name="kunde_a"):
        return next(c for c in self.cfg["customers"] if c["name"] == name)

    def release(self, systems=None):
        from umc import release as rel
        orig = rel.Releases.release_os
        rel.Releases.release_os = lambda self, *a, **k: True
        try:
            self.cfg["os_profiles"]["ubuntu-resolute"]["upgrade_released"] = False
            update_state(lambda s: s["freigaben"]["upgrade"][KEY].update(status="test_ok", test={"ok": True}))
            return self.osu.release(KEY, systems)
        finally:
            rel.Releases.release_os = orig

    def test_run_host_apt_order(self):
        self.cfg["os_profiles"]["ubuntu-resolute"]["upgrade_released"] = True
        ok, msg = self.osu.run_host(self.target(), self.entry(), PROD)
        self.assertTrue(ok, msg)
        r = self.remote
        order = ["sources apt noble resolute", "apt-get -s", "omd backup", "sudo omd stop kunde_a",
                 "site-hide kunde_a", "apt-get -q -y remove check-mk-community-2.5.0p24", "upgrade --without-new-pkgs",
                 "sudo reboot", "install check-mk-community-2.5.0p24", "site-show kunde_a", "sudo omd start kunde_a"]
        pos = [r.idx(p) for p in order]
        self.assertEqual(pos, sorted(pos))
        self.assertEqual(self.upd.os_updates, ["kunde_a"])            # vorher auf den neuesten Stand
        self.assertTrue(load_state()["hosts"]["kunde_a"]["os_upgrade"]["ok"])
        self.assertIn("Ubuntu 24.04 → Ubuntu 26.04 LTS", msg)

    def test_probe_failure_changes_nothing(self):
        self.cfg["os_profiles"]["ubuntu-resolute"]["upgrade_released"] = True
        self.remote.fail = {"apt-get -s": 100}
        ok, msg = self.osu.run_host(self.target(), self.entry(), PROD)
        self.assertFalse(ok)
        self.assertIn("Probelauf", msg)
        self.remote.idx("sources apt resolute noble")                    # Paketquellen zurück
        self.assertFalse(any("omd stop" in c or "remove check-mk" in c for c in self.remote.cmds))
        self.assertFalse(load_state()["hosts"]["kunde_a"]["os_upgrade"]["ok"])

    def test_preflight_blocks(self):
        self.cfg["os_profiles"]["ubuntu-resolute"]["upgrade_released"] = True
        self.remote.helper = ""
        ok, msg = self.osu.run_host(self.target(), self.entry(), PROD)
        self.assertIn("Hilfsprogramm", msg)
        self.remote.helper = "1"
        self.upd.repo.versions = ["2.5.0p25"]
        ok, msg = self.osu.run_host(self.target(), self.entry(), PROD)
        self.assertIn("Checkmk 2.5.0p24", msg)
        self.upd.repo.versions = ["2.5.0p24"]
        self.cfg["os_profiles"]["ubuntu-resolute"]["upgrade_released"] = False
        ok, msg = self.osu.run_host(self.target(), self.entry(), PROD)
        self.assertIn("noch nicht freigegeben", msg)
        self.assertFalse(any("omd stop" in c for c in self.remote.cmds))

    def test_failure_after_change_restarts_site(self):
        self.cfg["os_profiles"]["ubuntu-resolute"]["upgrade_released"] = True
        self.remote.fail = {"upgrade --without-new-pkgs": 100}
        self.remote.state["after"] = "ubuntu-noble"
        ok, msg = self.osu.run_host(self.target(), self.entry(), PROD)
        self.assertFalse(ok)
        self.assertIn("Handarbeit", msg)
        self.assertIn("site-show kunde_a", "\n".join(self.remote.cmds))
        self.assertIn("Site wieder gestartet", msg)

    def test_leapp_blockers_stop_before_changes(self):
        self.cfg["os_profiles"]["almalinux-9"] = {"id": "almalinux-9", "family": "dnf", "distro": "almalinux",
                                                  "version": "9.6", "label": "AlmaLinux 9", "repos": []}
        self.cfg["os_profiles"]["almalinux-10"] = {"id": "almalinux-10", "family": "dnf", "distro": "almalinux",
                                                   "version": "10", "label": "AlmaLinux 10", "repos": [],
                                                   "upgrade_from": "almalinux-9", "upgrade_released": True}
        self.remote.state.update(profile="almalinux-9", after="almalinux-10",
                                 report="BLOCKER: Missing required answers in the answer file")
        e = dict(self.entry(), key="almalinux-9>almalinux-10", **{"from": "almalinux-9"}, to="almalinux-10",
                 method="leapp", from_label="AlmaLinux 9", to_label="AlmaLinux 10")
        ok, msg = self.osu.run_host(self.target(), e, PROD)
        self.assertFalse(ok)
        self.assertIn("Missing required answers", msg)
        self.remote.idx("install leapp-upgrade leapp-data-almalinux")
        self.remote.idx("leapp-repos almalinux-9 almalinux-10 prod")
        self.assertFalse(any("omd stop" in c for c in self.remote.cmds))
        self.remote.state["report"] = ""
        self.remote.cmds.clear()
        ok, msg = self.osu.run_host(self.target(), e, PROD)
        self.assertTrue(ok, msg)
        pos = [self.remote.idx(p) for p in ("leapp preupgrade elevate", "dnf -y remove check-mk-community-2.5.0p24",
                                            "leapp upgrade elevate", "sudo reboot", "sources dnf almalinux-9 almalinux-10",
                                            "dnf -y --refresh install check-mk-community-2.5.0p24")]
        self.assertEqual(pos, sorted(pos))

    def test_labtest_marks_entry_and_keeps_lab_new(self):
        from umc import release as rel
        calls = []
        orig = rel.Releases.set_test
        rel.Releases.set_test = lambda self, *a, **k: calls.append(a) or True
        orig_reg = rel.register_os
        rel.register_os = lambda *a, **k: None
        try:
            self.assertTrue(self.osu.labtest("ubuntu-noble"))
        finally:
            rel.Releases.set_test, rel.register_os = orig, orig_reg
        e = self.entry()
        self.assertEqual(e["status"], "test_ok")
        self.assertEqual(e["test"]["systems"], ["labor1"])
        self.assertEqual(calls[0][:3], ("ubuntu-resolute", "pub-ubuntu-resolute-20261216-050000", True))
        self.assertNotIn("labor1", load_state().get("hosts", {}))         # Labor zählt nicht als Kundenfehler

    def test_release_and_window_order(self):
        self.assertFalse(self.osu.release(KEY))                            # ohne Test: nein
        self.assertTrue(self.release(["kunde_b", "zentrale"]))
        e = self.entry()
        self.assertEqual(e["status"], "freigegeben")
        self.assertEqual(sorted(e["systems"]), ["kunde_b", "zentrale"])
        self.assertTrue(self.cfg["os_profiles"]["ubuntu-resolute"]["upgrade_released"])
        self.assertEqual([t["name"] for t, _ in self.osu.pending()], ["kunde_b", "zentrale"])   # Master zuletzt
        from umc.overview import next_run_text, todo
        self.assertIn("OS-Upgrade für 2 System(e)", next_run_text(self.cfg))
        ran = []
        self.osu.run_host = lambda t, e, kind=PROD: ran.append(t["name"]) or (False, "kaputt")
        self.assertFalse(self.osu.run_window())
        self.assertEqual(ran, ["kunde_b"])                                 # Master nicht nach einem Fehler
        sy = self.entry()["systems"]
        self.assertEqual((sy["kunde_b"]["status"], sy["zentrale"]["status"]), ("fehler", "freigegeben"))
        self.assertTrue(any("fehlgeschlagen: kunde_b" in i["text"] for i in todo(self.cfg)))

    def test_release_without_systems_and_revoke(self):
        self.assertTrue(self.release([]))
        self.assertEqual(self.entry()["systems"], {})
        self.assertTrue(self.release(None))                                # alle mit dem alten OS
        self.assertEqual(sorted(self.entry()["systems"]), ["kunde_a", "kunde_b", "zentrale"])
        self.assertTrue(self.osu.revoke(KEY, ["kunde_a"]))
        self.assertEqual(self.entry()["systems"]["kunde_a"]["status"], "zurueckgezogen")
        self.assertEqual([t["name"] for t, _ in self.osu.pending()], ["kunde_b", "zentrale"])
        self.assertFalse(self.osu.release(KEY, ["labor1"]))                # Labor ist kein Produktivsystem

    def test_todo_and_hidden_target(self):
        from umc.overview import todo
        update_state(lambda s: s["freigaben"]["upgrade"][KEY].update(status="test_ok"))
        texts = [i["text"] for i in todo(self.cfg)]
        self.assertIn("OS-Upgrade Ubuntu 24.04 → Ubuntu 26.04 LTS prüfen und freigeben", texts)
        self.assertTrue(osupgrade.hidden_target(self.cfg, "ubuntu-resolute"))
        self.assertFalse(osupgrade.hidden_target(self.cfg, "ubuntu-noble"))

    def test_web_args(self):
        from umc import webui
        b = webui.Jobs()._build
        _, a, _ = b(self.cfg, {"cmd": "os-upgrade", "action": "release", "key": KEY, "only": ["kunde_a"],
                               "comment": "ok"})
        self.assertEqual(a, ["os-upgrade", "release", KEY, "--only", "kunde_a", "--kommentar", "ok"])
        _, a, _ = b(self.cfg, {"cmd": "os-upgrade", "action": "release", "key": KEY, "none": True, "untested": True})
        self.assertEqual(a, ["os-upgrade", "release", KEY, "--keine", "--ohne-test"])
        _, a, _ = b(self.cfg, {"cmd": "os-upgrade", "action": "run", "only": ["kunde_b"]})
        self.assertEqual(a, ["os-upgrade", "run", "--only", "kunde_b"])
        for bad in ({"action": "release", "key": "x>y"}, {"action": "rm"},
                    {"action": "release", "key": KEY, "only": ["fremd"]},
                    {"action": "test-result", "key": KEY, "ok": True}):
            with self.assertRaises(ValueError):
                b(self.cfg, dict(bad, cmd="os-upgrade"))


class DiscoverTest(unittest.TestCase):
    def setUp(self):
        reset_state()
        from umc import config
        self.cfg = setup_cfg()
        self.cfg["os_profiles"]["rocky-9"] = {"id": "rocky-9", "family": "dnf", "distro": "rocky", "version": "9.5",
                                              "label": "Rocky Linux 9.5", "repos": [], "enabled": True}
        config.save(self.cfg)
        for n in ("kunde_a", "zentrale", "labor1"):
            inv(n, "2.5.0p24", os_version="24.04")
        inv("kunde_b", "2.5.0p24", profile="rocky-9", os_id="rocky", os_version="9.5", label="Rocky Linux 9.5")
        self.upd = FakeUpd(self.cfg, FakeRemote())

    def test_discover(self):
        osu = osupgrade.OsUpgrade(self.upd)
        fresh = osu.discover()
        self.assertEqual(sorted(fresh), ["rocky-9>rocky-10", KEY])
        es = osupgrade.entries()
        self.assertEqual(es[KEY]["status"], "neu")
        self.assertEqual(es[KEY]["method"], "apt")
        self.assertEqual(es["rocky-9>rocky-10"]["status"], "nicht_moeglich")
        p = self.cfg["os_profiles"]["ubuntu-resolute"]
        self.assertEqual((p["codename"], p["upgrade_from"], p["upgrade_released"]), ("resolute", "ubuntu-noble", False))
        self.assertNotIn("rocky-10", self.cfg["os_profiles"])
        self.assertIn(("ubuntu-resolute", PROD), self.upd.repo.empty)      # Repo 2 leer, aber vorhanden
        self.assertEqual(osu.discover(), [])                                # nur einmal
        osu.after_sync()
        self.assertEqual(osupgrade.entries()[KEY]["checkmk"], {"2.5.0p24": "ok"})
        self.assertEqual(osupgrade.entries()[KEY]["note"], "")
        self.assertEqual(osupgrade.entries()[KEY]["snapshot"], "pub-ubuntu-resolute-20261216-050000")
        from umc.repo import Repo
        r = Repo(self.cfg, Log(echo=False))
        self.assertIn("ubuntu-resolute", [x["id"] for x in r.profiles()])  # wird gespiegelt


class LabVersionTest(unittest.TestCase):
    """Fehlt Checkmk nur für die Kunden-Version, läuft der Labortest trotzdem (Hinweis statt Blocker)."""
    def setUp(self):
        reset_state()
        self.cfg = setup_cfg()
        self.cfg["os_profiles"]["ubuntu-resolute"] = resolute()
        for n in ("kunde_a", "kunde_b", "zentrale"):
            inv(n, "2.5.0", os_version="24.04")
        inv("labor1", "2.5.0p24", os_version="24.04")
        e = {"key": KEY, "from": "ubuntu-noble", "to": "ubuntu-resolute", "from_label": "Ubuntu 24.04",
             "to_label": "Ubuntu 26.04 LTS", "method": "apt", "reason": "", "status": "neu", "systems": {},
             "checkmk": {}, "found": "2026-12-16T05:00:00+01:00"}
        update_state(lambda s: s.setdefault("freigaben", {}).setdefault("upgrade", {}).update({KEY: e}))
        self.upd = FakeUpd(self.cfg, FakeRemote())
        self.upd.repo.fetch_version = lambda v, profs: {profs[0]["id"]: "fehlt" if v == "2.5.0" else "ok"}

    def test_customer_version_missing_is_only_a_hint(self):
        osu = osupgrade.OsUpgrade(self.upd)
        osu.after_sync()
        e = osupgrade.entries()[KEY]
        self.assertEqual(e["checkmk"], {"2.5.0": "fehlt", "2.5.0p24": "ok"})
        self.assertEqual(e["note"], "")                                    # Labortest kann laufen
        self.assertIn("kunde_a, kunde_b, zentrale", e["hint"])
        self.assertIn("Hinweis: Checkmk 2.5.0 gibt es", osupgrade.text(self.cfg, e))
        ran = []
        osu.labtest = lambda key, notify=True: ran.append(key) or True
        osu.run_open_labtests()
        self.assertEqual(ran, [KEY])

    def test_lab_version_missing_blocks_labtest(self):
        self.upd.repo.fetch_version = lambda v, profs: {profs[0]["id"]: "fehlt"}
        osu = osupgrade.OsUpgrade(self.upd)
        osu.after_sync()
        self.assertIn("2.5.0p24 (Labor)", osupgrade.entries()[KEY]["note"])
        ran = []
        osu.labtest = lambda key, notify=True: ran.append(key) or True
        osu.run_open_labtests()
        self.assertEqual(ran, [])


if __name__ == "__main__":
    unittest.main()
