"""Tests Etappe 3: Labor-Systeme, Labortest, Meldungen (neue Stände, Erinnerung, OS-Major), Local Check."""
import datetime as dt
import io
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from tests import HOME_DIR  # noqa: F401  (setzt UMC_HOME)

from umc import config, notify, release
from umc.common import CONF_FILE, STATE_DIR, Log, load_state, now, update_state
from umc.keys import PROD, TEST
from umc.lab import Lab
from umc.labtest import LabTest, effective_mode, next_step
from umc.release import Releases, cmk_key, data

ED = "community"


def iso(days_ago=0):
    return (now() - dt.timedelta(days=days_ago)).isoformat(timespec="seconds")


def base_cfg():
    cfg = config.default_config()
    cfg["os_profiles"] = {"ubuntu-noble": {"id": "ubuntu-noble", "family": "apt", "distro": "ubuntu",
                                           "codename": "noble", "label": "Ubuntu 24.04", "enabled": True,
                                           "mirrors": [], "repos": []}}
    cfg["master"].update({"name": "zentrale", "host": "10.0.0.1", "site": "zentrale"})
    cfg["customers"] = [dict(config.new_customer(), name="kunde_a", host="10.0.0.2", site="kunde_a")]
    cfg["lab_systems"] = [dict(config.new_lab(), name="labor1", host="10.0.9.1", site="labor")]
    return cfg


def reset_state():
    (STATE_DIR / "state.json").unlink(missing_ok=True)


def add_cmk(ver, status="neu", found=None, major=False, files=("ubuntu-noble",), test=None):
    def fn(s):
        d = s.setdefault("freigaben", {}).setdefault("checkmk", {})
        s["freigaben"].setdefault("os", {})
        d[cmk_key(ED, ver)] = {"edition": ED, "version": ver, "found": found or iso(), "status": status,
                               "files": {f: {"name": f"x-{ver}.deb", "sha256": "0"} for f in files},
                               "in_test": True, "test": test, "release": None, "history": [],
                               **({"major": True} if major else {})}
    update_state(fn)


def add_os(pid, snap, status="neu", found=None):
    def fn(s):
        d = s.setdefault("freigaben", {})
        d.setdefault("checkmk", {})
        d.setdefault("os", {}).setdefault(pid, {})[snap] = {
            "profile": pid, "snapshot": snap, "found": found or iso(), "status": status, "in_test": True,
            "summary": {"base": "pub-alt", "changed": 2, "added": 1, "removed": 0, "kernel": True,
                        "packages": ["openssl 3.0.1 -> 3.0.2"]}, "test": None, "release": None, "history": []}
    update_state(fn)


def inv(name, ver=None, profile="ubuntu-noble", **kw):
    info = {"profile": profile, "label": kw.pop("label", "Ubuntu 24.04"), "os_id": kw.pop("os_id", "ubuntu"),
            "os_version": kw.pop("os_version", "24.04"), **kw}
    if ver:
        info.update(checkmk=f"{ver}.{ED}", edition=ED)
    update_state(lambda s: s.setdefault("inventory", {}).update({name: info}))


class FakeRemote:
    def __init__(self):
        self.runs, self.web, self.omd_rc = [], "200", 0

    def out(self, t, cmd, tunnel=False, timeout=60):
        if "omd status -b" in cmd:
            return self.omd_rc, "apache 0\nrrdcached 1\nOVERALL 1" if self.omd_rc else "apache 0\nOVERALL 0"
        if "/dev/tcp/127.0.0.1/80" in cmd:
            return 0, self.web
        if cmd.startswith("ls -1"):
            return 0, "\n".join(r for r in self.runs if r.endswith(".tar.gz"))
        return 0, ""

    def run(self, t, cmd, **kw):
        self.runs.append(cmd)
        if "omd backup" in cmd and "basis/" in cmd:
            self.runs.append(cmd.split("> ")[-1].replace("~", "/home/svc"))
        return 0, ""


class FakeRepo:
    def __init__(self, cfg):
        self.cfg, self.log, self.dry = cfg, Log(echo=False), False
        self.sig_failures, self.new_checkmk, self.new_os = [], [], []
        self.cur = {TEST: "pub-ubuntu-noble-20261202-050000", PROD: "pub-ubuntu-noble-20261201-050000"}
        self.published = []

    def profile(self, pid):
        return self.cfg["os_profiles"].get(pid)

    def repo_versions(self, p, kind=PROD):
        return ["2.5.0p1", "2.5.0p2", "2.5.0p3"]

    def available_versions(self, p, kind=PROD):
        return ["2.5.0p1", "2.5.0p2", "2.5.0p3"]

    def publish_empty(self, p, kind=TEST):
        self.published.append(("leer", kind))
        self.cur[kind] = None
        return True

    def current_snapshot(self, p, kind=PROD):
        return self.cur.get(kind)

    def published_snapshot(self, p, kind=PROD):
        return self.cur.get(kind) or ""

    def snapshots(self, p, kind=TEST):
        return ["pub-ubuntu-noble-20261201-050000", "pub-ubuntu-noble-20261202-050000"]

    def snapshot_time(self, p, name):
        return name[-15:]

    def publish_os(self, p, snap, kind):
        self.published.append((snap, kind))
        self.cur[kind] = snap
        return True


class FakeUpd:
    def __init__(self, cfg, versions):
        self.cfg, self.repo, self.log, self.dry = cfg, FakeRepo(cfg), Log(echo=False), False
        self.remote, self.ver, self.calls, self.reports = FakeRemote(), dict(versions), [], []
        self.fail_update, self.down = False, set()

    def labs(self, only=None):
        return [dict(t, role="labor") for t in self.cfg["lab_systems"] if t.get("enabled", True)]

    def detect(self, t, pending=False):
        if t["name"] in self.down:
            return None
        info = {"profile": "ubuntu-noble", "label": "Ubuntu 24.04", "pending": 0}
        if self.ver.get(t["name"]):
            info.update(checkmk=f"{self.ver[t['name']]}.{ED}", edition=ED)
        update_state(lambda s: s.setdefault("inventory", {}).update({t["name"]: info}))
        return info

    def checkmk_update_site(self, t, target, allow_major=False):
        self.calls.append(("update", t["name"], target))
        if self.fail_update:
            return False, "omd update rc 1"
        self.ver[t["name"]] = target
        return True, f"-> {target}"

    def os_update_host(self, t):
        self.calls.append(("os", t["name"]))
        return True, "3 Pakete aktualisiert"

    def site_version(self, t):
        return f"{self.ver[t['name']]}.{ED}"

    def _safe(self, fn, t, *a):
        return fn(t, *a)

    def _fail(self, name, kind, msg):
        return False, msg

    def summary(self, title, res):
        self.reports.append((title, res))


def entry(ver):
    return data()["checkmk"][cmk_key(ED, ver)]


class ConfigTest(unittest.TestCase):
    def test_old_reset_setting_is_migrated(self):
        cfg = base_cfg()
        cfg["labtest"].pop("start")
        cfg["labtest"]["reset"] = True
        config.save(cfg)
        try:
            loaded = config.load()
        finally:
            CONF_FILE.unlink()
        self.assertNotIn("reset", loaded["labtest"])
        self.assertEqual(loaded["labtest"]["start"], "labor")
        self.assertTrue(loaded["labtest"]["rollback"])

    def test_lab_systems_are_loaded_with_role_and_found_by_name(self):
        cfg = base_cfg()
        cfg["lab_systems"][0].pop("role")
        config.save(cfg)
        try:
            loaded = config.load()
        finally:
            CONF_FILE.unlink()
        lab = loaded["lab_systems"][0]
        self.assertEqual(lab["role"], "labor")
        self.assertEqual(config.channel_of(lab), "labor")
        self.assertEqual(config.repo_kind(lab), "test")
        self.assertEqual(config.find_target(loaded, "labor1")["host"], "10.0.9.1")
        self.assertEqual(config.find_target(loaded, "zentrale")["role"], "master")
        self.assertIn("labor1", config.all_names(loaded))

    def test_updater_includes_labs_only_for_inventory_and_check(self):
        from umc.updates import Updater
        cfg = base_cfg()
        upd = Updater(cfg, Log(echo=False), None, None, None)
        names = [t["name"] for t in upd.all_targets()]
        self.assertEqual(names, ["kunde_a", "zentrale", "labor1"])
        self.assertEqual([t["name"] for t in upd.all_targets(labs=False)], ["kunde_a", "zentrale"])
        self.assertEqual([t["name"] for t in upd.customers()], ["kunde_a"])
        self.assertEqual(upd.labs(["labor1"])[0]["role"], "labor")


class BaselineTest(unittest.TestCase):
    def setUp(self):
        reset_state()

    def test_production_versions_and_baseline(self):
        cfg = base_cfg()
        inv("zentrale", "2.5.0p1")
        add_cmk("2.5.0p1", "freigegeben")
        add_cmk("2.5.0p3", "freigegeben")
        add_cmk("2.5.0p4")
        add_cmk("2.6.0p1", major=True)
        self.assertEqual(release.production_versions(cfg, ED), {"2.5.0p1", "2.5.0p3"})
        self.assertEqual(release.baseline(cfg, ED, "2.5.0p4"), "2.5.0p3")
        self.assertEqual(release.baseline(cfg, ED, "2.5.0p2"), "2.5.0p1")
        self.assertEqual(release.baseline(cfg, ED, "2.6.0p1"), "2.5.0p3")     # Major: Stand des alten Zweigs
        self.assertIsNone(release.baseline(cfg, ED, "2.5.0p1"))

    def test_set_test_running_and_aborted_restores_status(self):
        cfg = base_cfg()
        add_cmk("2.5.0p2", "test_ok", test={"ok": True, "time": iso(1)})
        rel = Releases(FakeRepo(cfg))
        k = cmk_key(ED, "2.5.0p2")
        rel.set_test("checkmk", k, False, running=True)
        self.assertEqual(entry("2.5.0p2")["status"], "im_test")
        rel.set_test("checkmk", k, False, aborted=True, comment="Labor aus")
        e = entry("2.5.0p2")
        self.assertEqual(e["status"], "test_ok")
        self.assertEqual(e["abort"]["reason"], "Labor aus")
        self.assertEqual(e["history"][-1]["event"], "test_abgebrochen")
        # freigegebene Staende behalten ihren Status auch waehrend eines Tests
        add_cmk("2.5.0p1", "freigegeben")
        rel.set_test("checkmk", cmk_key(ED, "2.5.0p1"), False, running=True)
        self.assertEqual(entry("2.5.0p1")["status"], "freigegeben")

    def test_register_os_marks_older_untested_as_replaced(self):
        cfg = base_cfg()
        repo = FakeRepo(cfg)
        repo.cur[PROD] = None
        add_os("ubuntu-noble", "pub-ubuntu-noble-20261201-050000", "neu")
        add_os("ubuntu-noble", "pub-ubuntu-noble-20261130-050000", "test_ok")
        release.register_os(repo, "ubuntu-noble", "pub-ubuntu-noble-20261202-050000")
        lst = data()["os"]["ubuntu-noble"]
        self.assertEqual(lst["pub-ubuntu-noble-20261201-050000"]["status"], "ersetzt")
        self.assertEqual(lst["pub-ubuntu-noble-20261130-050000"]["status"], "test_ok")
        self.assertEqual(lst["pub-ubuntu-noble-20261202-050000"]["status"], "neu")


class CheckmkLabTest(unittest.TestCase):
    def setUp(self):
        reset_state()
        self.cfg = base_cfg()
        inv("zentrale", "2.5.0p1")
        inv("kunde_a", "2.5.0p1")
        add_cmk("2.5.0p1", "freigegeben")
        add_cmk("2.5.0p2")

    def test_patch_passes_and_keeps_basis_backup(self):
        upd = FakeUpd(self.cfg, {"labor1": "2.5.0p1"})
        lt = LabTest(upd)
        self.assertTrue(lt.checkmk("2.5.0p2"))
        e = entry("2.5.0p2")
        self.assertEqual(e["status"], "test_ok")
        self.assertTrue(e["test"]["ok"])
        self.assertEqual(e["test"]["by"], "labortest")
        self.assertEqual(e["test"]["systems"][0]["name"], "labor1")
        self.assertIn("Weboberfläche antwortet", e["test"]["comment"])
        self.assertIn(("update", "labor1", "2.5.0p2"), upd.calls)
        self.assertTrue(any("omd backup -N labor" in r and "/basis/labor_2.5.0p1_" in r for r in upd.remote.runs))
        self.assertEqual([h["event"] for h in e["history"]][-2:], ["im_test", "test_ok"])

    def test_newer_lab_tests_from_installed_version(self):
        # Standard: kein Zuruecksetzen – das Labor steht auf der zuletzt getesteten Version (p2), getestet wird p2 -> p3
        upd = FakeUpd(self.cfg, {"labor1": "2.5.0p2"})
        add_cmk("2.5.0p3")
        with mock.patch.object(Lab, "checkmk_back", side_effect=AssertionError("kein Zuruecksetzen erwartet")):
            self.assertTrue(LabTest(upd).checkmk("2.5.0p3"))
        self.assertEqual(upd.calls, [("update", "labor1", "2.5.0p3")])
        self.assertNotIn("zurückgesetzt", entry("2.5.0p3")["test"]["comment"])
        self.assertEqual(upd.ver["labor1"], "2.5.0p3")          # bleibt installiert

    def test_production_start_resets_first(self):
        upd = FakeUpd(self.cfg, {"labor1": "2.5.0p2"})
        backs = []

        def back(self_lab, t, target, fetch=True):
            backs.append((target, fetch))
            upd.ver[t["name"]] = target
            return True, f"-> {target}"
        add_cmk("2.5.0p3")
        with mock.patch.object(Lab, "checkmk_back", back):
            self.assertTrue(LabTest(upd).checkmk("2.5.0p3", start="produktiv"))
        self.assertIn("auf 2.5.0p1 zurückgesetzt (Produktivstand)", entry("2.5.0p3")["test"]["comment"])
        self.assertEqual(backs, [("2.5.0p1", False)])            # nichts nachladen
        self.assertEqual(upd.ver["labor1"], "2.5.0p3")

    def test_lab_on_same_version_is_reset_automatically(self):
        upd = FakeUpd(self.cfg, {"labor1": "2.5.0p2"})

        def back(self_lab, t, target, fetch=True):
            upd.ver[t["name"]] = target
            return True, f"-> {target}"
        with mock.patch.object(Lab, "checkmk_back", back):
            self.assertTrue(LabTest(upd).checkmk("2.5.0p2"))
        self.assertIn("auf 2.5.0p1 zurückgesetzt (Labor stand schon auf 2.5.0p2)", entry("2.5.0p2")["test"]["comment"])
        self.assertEqual(upd.calls, [("update", "labor1", "2.5.0p2")])

    def test_lab_on_same_version_without_older_stand_is_not_testable(self):
        reset_state()
        add_cmk("2.5.0p2")                                       # nichts freigegeben, kein Backup
        upd = FakeUpd(self.cfg, {"labor1": "2.5.0p2"})
        self.assertIsNone(LabTest(upd).checkmk("2.5.0p2"))
        self.assertIn("kein älterer Stand", entry("2.5.0p2")["abort"]["reason"])
        self.assertFalse(upd.calls)

    def test_failed_checks_roll_back_to_previous_version(self):
        upd = FakeUpd(self.cfg, {"labor1": "2.5.0p1"})
        upd.remote.web = "000"
        backs = []

        def back(self_lab, t, target, fetch=True):
            backs.append(target)
            upd.ver[t["name"]] = target
            return True, f"-> {target}"
        with mock.patch.object(Lab, "checkmk_back", back):
            self.assertFalse(LabTest(upd).checkmk("2.5.0p2"))
        self.assertEqual(backs, ["2.5.0p1"])
        self.assertIn("zurück auf 2.5.0p1", entry("2.5.0p2")["test"]["comment"])
        self.assertEqual(upd.ver["labor1"], "2.5.0p1")
        # ohne Rollback bleibt die fehlerhafte Version zur Analyse stehen
        self.cfg["labtest"]["rollback"] = False
        upd2 = FakeUpd(self.cfg, {"labor1": "2.5.0p1"})
        upd2.remote.web = "000"
        with mock.patch.object(Lab, "checkmk_back", side_effect=AssertionError("kein Rollback erwartet")):
            self.assertFalse(LabTest(upd2).checkmk("2.5.0p2"))
        self.assertEqual(upd2.ver["labor1"], "2.5.0p2")

    def test_repo1_listing_shows_version_installed_in_lab(self):
        from umc.overview import repo_listing
        add_cmk("2.5.0p2", "test_ok", test={"ok": True, "time": iso(0), "by": "labortest"})
        inv("labor1", "2.5.0p2")

        class R:
            def published_checkmk_files(self, p, kind):
                v = "2.5.0p2" if kind == TEST else "2.5.0p1"
                return [Path(f"check-mk-community-{v}_0.noble_amd64.deb")]
        r1 = repo_listing(self.cfg, R(), current={})["repo1"]
        self.assertEqual(r1[0]["version"], "2.5.0p2")
        self.assertIn("technische Prüfung bestanden", r1[0]["text"])
        self.assertIn("im Labor installiert (labor1)", r1[0]["text"])

    def test_manual_reset(self):
        upd = FakeUpd(self.cfg, {"labor1": "2.5.0p3"})
        backs = []

        def back(self_lab, t, target, fetch=True):
            backs.append((target, fetch))
            return True, f"-> {target}"
        bk = {"2.5.0p2": "/b/labor_2.5.0p2_x.tar.gz", "2.5.0p1": "/b/basis/labor_2.5.0p1_x.tar.gz",
              "2.5.0p3": "/b/labor_2.5.0p3_x.tar.gz"}
        with mock.patch.object(Lab, "checkmk_back", back), mock.patch.object(Lab, "backups", lambda self_lab, t: bk):
            self.assertTrue(LabTest(upd).reset())
            self.assertTrue(LabTest(upd).reset(["labor1"], "produktiv"))
            self.assertTrue(LabTest(upd).reset(None, "2.5.0p1"))
            self.assertFalse(LabTest(upd).reset(["kunde_a"]))
        self.assertEqual(backs, [("2.5.0p2", False), ("2.5.0p1", False), ("2.5.0p1", False)])

    def test_older_lab_is_brought_to_production_first(self):
        add_cmk("2.5.0p3")
        add_cmk("2.5.0p2", "freigegeben")
        upd = FakeUpd(self.cfg, {"labor1": "2.5.0p1"})
        self.assertTrue(LabTest(upd).checkmk("2.5.0p3"))
        self.assertEqual(upd.calls, [("update", "labor1", "2.5.0p2"), ("update", "labor1", "2.5.0p3")])

    def test_failed_update_and_failed_checks(self):
        upd = FakeUpd(self.cfg, {"labor1": "2.5.0p1"})
        upd.fail_update = True
        self.assertFalse(LabTest(upd).checkmk("2.5.0p2"))
        self.assertEqual(entry("2.5.0p2")["status"], "test_fehler")
        self.assertIn("automatischer Rollback auf 2.5.0p1", entry("2.5.0p2")["test"]["comment"])
        # erneuter Test nach Korrektur, diesmal antwortet die Weboberflaeche nicht
        with mock.patch.object(Lab, "checkmk_back", lambda self_lab, t, v, fetch=True: (True, f"-> {v}")):
            upd2 = FakeUpd(self.cfg, {"labor1": "2.5.0p1"})
            upd2.remote.web = "000"
            self.assertFalse(LabTest(upd2).checkmk("2.5.0p2"))
            self.assertIn("Weboberfläche antwortet nicht", entry("2.5.0p2")["test"]["comment"])
            upd3 = FakeUpd(self.cfg, {"labor1": "2.5.0p1"})
            upd3.remote.omd_rc = 1
            self.assertFalse(LabTest(upd3).checkmk("2.5.0p2"))
            self.assertIn("Dienste laufen nicht: rrdcached", entry("2.5.0p2")["test"]["comment"])

    def test_unreachable_lab_aborts_and_notifies_once(self):
        upd = FakeUpd(self.cfg, {"labor1": "2.5.0p1"})
        upd.down.add("labor1")
        sent = []
        with mock.patch("umc.notify.Notifier.enabled", new_callable=mock.PropertyMock, return_value=True), \
                mock.patch("umc.notify.Notifier.send", lambda self, *a, **k: sent.append(a) or (True, None)):
            self.assertIsNone(LabTest(upd).checkmk("2.5.0p2"))
            self.assertIsNone(LabTest(upd).checkmk("2.5.0p2"))
        e = entry("2.5.0p2")
        self.assertEqual(e["status"], "neu")
        self.assertIn("nicht erreichbar: labor1", e["abort"]["reason"])
        self.assertEqual(len(sent), 1)
        self.assertIn("Labortest nicht möglich", sent[0][0])

    def test_result_notification_with_next_step(self):
        self.cfg["release"]["checkmk"] = {"mode": "nach_test", "wait_days": 2}
        upd = FakeUpd(self.cfg, {"labor1": "2.5.0p1"})
        sent = []
        with mock.patch("umc.notify.Notifier.enabled", new_callable=mock.PropertyMock, return_value=True), \
                mock.patch("umc.notify.Notifier.send", lambda self, *a, **k: sent.append(a) or (True, None)):
            LabTest(upd).checkmk("2.5.0p2")
        title, level, lines = sent[0][0], sent[0][1], sent[0][2]
        self.assertEqual(title, "Labor: technische Prüfung bestanden – Checkmk 2.5.0p2")
        self.assertEqual(level, "ok")
        self.assertTrue(any("automatisch freigegeben" in x for x in lines))
        self.assertTrue(any("Bleibt im Labor installiert (labor1)" in x for x in lines))
        # von Hand freizugeben: bereit fuer die eigene Pruefung
        self.cfg["release"]["checkmk"] = {"mode": "manuell", "wait_days": 0}
        self.assertEqual(next_step(self.cfg, "checkmk", entry("2.5.0p2")),
                         "Bereit für deine Prüfung im Labor und die Freigabe (von Hand).")

    def test_candidates_newest_per_branch_major_switch_and_os(self):
        add_cmk("2.5.0p3")
        add_cmk("2.6.0p1", major=True)
        add_cmk("2.5.0p0", "test_fehler")
        inv("labor1", "2.5.0p1")
        upd = FakeUpd(self.cfg, {"labor1": "2.5.0p1"})
        add_os("ubuntu-noble", "pub-ubuntu-noble-20261202-050000")
        add_os("ubuntu-noble", "pub-ubuntu-noble-20261201-050000")
        c = LabTest(upd).candidates()
        self.assertEqual(c, [("os", "ubuntu-noble", "pub-ubuntu-noble-20261202-050000"),
                             ("checkmk", ED, "2.5.0p3"), ("checkmk", ED, "2.6.0p1")])
        self.cfg["labtest"]["major"] = False
        self.cfg["labtest"]["os"] = False
        self.assertEqual(LabTest(upd).candidates(), [("checkmk", ED, "2.5.0p3")])

    def test_run_open_tests_os_first_then_checkmk(self):
        inv("labor1", "2.5.0p1")
        add_os("ubuntu-noble", "pub-ubuntu-noble-20261202-050000")
        upd = FakeUpd(self.cfg, {"labor1": "2.5.0p1"})
        self.assertTrue(LabTest(upd).run_open(notify=False))
        self.assertEqual(upd.calls[0], ("os", "labor1"))
        self.assertEqual(upd.calls[1], ("update", "labor1", "2.5.0p2"))
        self.assertEqual(data()["os"]["ubuntu-noble"]["pub-ubuntu-noble-20261202-050000"]["status"], "test_ok")
        self.assertEqual(upd.reports[-1][0], "Labortest")

    def test_os_test_of_older_snapshot_switches_test_repo_back(self):
        inv("labor1", "2.5.0p1")
        add_os("ubuntu-noble", "pub-ubuntu-noble-20261201-050000")
        upd = FakeUpd(self.cfg, {"labor1": "2.5.0p1"})
        self.assertTrue(LabTest(upd).os("ubuntu-noble", "pub-ubuntu-noble-20261201-050000", notify=False))
        self.assertEqual(upd.repo.published, [("pub-ubuntu-noble-20261201-050000", TEST),
                                              ("pub-ubuntu-noble-20261202-050000", TEST)])

    def test_stale_running_test_is_recovered(self):
        add_cmk("2.5.0p3")
        rel = Releases(FakeRepo(self.cfg))
        rel.set_test("checkmk", cmk_key(ED, "2.5.0p3"), False, running=True)

        def age(s):
            s["freigaben"]["checkmk"][cmk_key(ED, "2.5.0p3")]["history"][-1]["time"] = iso(1)
        update_state(age)
        LabTest(FakeUpd(self.cfg, {})).recover_stale()
        self.assertEqual(entry("2.5.0p3")["status"], "neu")

    def test_effective_mode_and_next_step(self):
        cfg = self.cfg
        cfg["release"]["checkmk"] = {"mode": "nach_test", "wait_days": 0, "ohne_labor": "ungetestet"}
        e = dict(entry("2.5.0p2"))
        self.assertEqual(effective_mode(cfg, "checkmk", e, has_lab=False), "ungetestet")
        self.assertEqual(effective_mode(cfg, "checkmk", dict(e, major=True)), "manuell")
        self.assertIn("Wartet auf deine Freigabe", next_step(cfg, "checkmk", dict(e, major=True)))
        self.assertIn("nicht automatisch", next_step(cfg, "checkmk", dict(e, status="test_fehler")))


class NotifyTest(unittest.TestCase):
    def setUp(self):
        reset_state()
        self.cfg = base_cfg()
        self.sent = []
        self.p1 = mock.patch("umc.notify.Notifier.enabled", new_callable=mock.PropertyMock, return_value=True)
        self.p2 = mock.patch("umc.notify.Notifier.send",
                             lambda _s, *a, **k: self.sent.append(a) or (True, None))
        self.p1.start()
        self.p2.start()

    def tearDown(self):
        self.p1.stop()
        self.p2.stop()

    def test_announce_new_versions_with_audience_and_os_summary(self):
        self.cfg["customers"].append(dict(config.new_customer(), name="kunde_rocky", host="10.0.0.3",
                                          site="kunde_rocky"))
        inv("zentrale", "2.5.0p1")
        inv("kunde_a", "2.5.0p1")
        inv("kunde_rocky", "2.5.0p1", profile="rocky-8", label="Rocky Linux 8")
        inv("labor1", "2.5.0p1")
        add_cmk("2.5.0p2", files=("ubuntu-noble", "rocky-8"))
        add_cmk("2.6.0p1", major=True)
        add_os("ubuntu-noble", "pub-ubuntu-noble-20261202-050000")
        repo = FakeRepo(self.cfg)
        repo.new_checkmk = [(ED, "2.5.0p2"), (ED, "2.6.0p1")]
        repo.new_os = [("ubuntu-noble", "pub-ubuntu-noble-20261202-050000")]
        self.assertTrue(notify.announce_new(self.cfg, Log(echo=False), repo))
        title, level, lines = self.sent[0][:3]
        text = "\n".join(lines)
        self.assertEqual((title, level), ("Neu in Repo 1", "warn"))
        self.assertIn("**Checkmk 2.5.0p2** (community, Patch) – betrifft: kunde_a, kunde_rocky, zentrale", text)
        self.assertIn("**neue Major-Version**", text)
        self.assertIn("nicht verfügbar für: kunde_rocky (Rocky Linux 8)", text)
        self.assertIn("Labortest startet automatisch.", text)
        self.assertIn("neuer Kernel", text)
        self.assertIn("betrifft 2 System(e) (kunde_a, zentrale)", text)
        self.assertIn("openssl", text)
        # ausgeschaltet -> keine Meldung
        self.cfg["notify"]["new_versions"] = False
        self.assertFalse(notify.announce_new(self.cfg, Log(echo=False), repo))

    def test_reminder_only_for_waiting_actions_and_only_once(self):
        repo = FakeRepo(self.cfg)
        add_cmk("2.5.0p2", "test_ok", test={"ok": True, "time": iso(5)})        # manuell -> erinnern
        add_cmk("2.5.0p3", "neu", found=iso(1))                                  # zu jung
        add_cmk("2.5.0p4", "test_fehler", test={"ok": False, "time": iso(4)})   # Handlung noetig
        items = notify.remind_waiting(self.cfg, Log(echo=False), repo)
        self.assertEqual(len(items), 2)
        self.assertTrue(items[0].startswith("Checkmk 2.5.0p2: Test bestanden seit 5 Tagen"))
        self.assertEqual(self.sent[0][0], "Freigaben warten")
        self.assertEqual(notify.remind_waiting(self.cfg, Log(echo=False), repo), [])   # erst nach remind_days
        # automatische Freigabe geplant -> keine Erinnerung
        reset_state()
        self.cfg["release"]["checkmk"] = {"mode": "nach_test", "wait_days": 10}
        inv("labor1", "2.5.0p1")
        add_cmk("2.5.0p2", "test_ok", test={"ok": True, "time": iso(5)})
        self.assertEqual(notify.remind_waiting(self.cfg, Log(echo=False), repo), [])
        self.cfg["notify"]["remind_days"] = 0
        self.assertEqual(notify.remind_waiting(self.cfg, Log(echo=False), repo), [])

    def test_os_major_hint_once_per_system(self):
        inv("kunde_a", "2.5.0p1", os_version="22.04", label="Ubuntu 22.04.5 LTS")
        inv("zentrale", "2.5.0p1", os_version="26.04", label="Ubuntu 26.04 LTS")
        inv("labor1", os_version="20.04")
        found = notify.os_major_check(self.cfg, Log(echo=False))
        self.assertEqual(list(found), ["kunde_a"])
        self.assertEqual(found["kunde_a"]["latest"], "26.04")
        self.assertEqual(self.sent[0][0], "Neue OS-Major-Version verfügbar")
        self.assertIn("Es wird **nichts automatisch** eingespielt", "\n".join(self.sent[0][2]))
        notify.os_major_check(self.cfg, Log(echo=False))
        self.assertEqual(len(self.sent), 1)                      # nur einmal je System
        self.cfg["notify"]["os_latest"] = {"ubuntu": "28.04"}
        notify.os_major_check(self.cfg, Log(echo=False))
        self.assertEqual(len(self.sent), 2)                      # neue Version -> neue Meldung
        lc = "\n".join(notify.localcheck_lines(self.cfg))
        self.assertIn('0 "Updatemanager OS-Versionen" os_major=2', lc)

    def test_localcheck_releases_service(self):
        add_cmk("2.5.0p2", "test_ok", test={"ok": True, "time": iso(1)})
        lines = notify.localcheck_lines(self.cfg)
        svc = next(x for x in lines if '"Updatemanager Freigaben"' in x)
        self.assertTrue(svc.startswith("0 "))
        add_cmk("2.5.0p3", "test_fehler", test={"ok": False, "time": iso(0)})
        svc = next(x for x in notify.localcheck_lines(self.cfg) if '"Updatemanager Freigaben"' in x)
        self.assertTrue(svc.startswith("1 "))
        self.assertIn("FEHLGESCHLAGEN: Checkmk 2.5.0p3", svc)
        self.assertIn("test_fehler=1", svc)


class CliTest(unittest.TestCase):
    def setUp(self):
        reset_state()
        self.cfg = base_cfg()
        config.save(self.cfg)

    def tearDown(self):
        CONF_FILE.unlink(missing_ok=True)

    def run_cli(self, *argv):
        from umc import cli
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(list(argv))
        return rc, buf.getvalue()

    def test_lab_systems_os_majors_and_usage(self):
        inv("labor1", "2.5.0p1")
        inv("kunde_a", os_version="22.04", label="Ubuntu 22.04")
        update_state(lambda s: s.setdefault("freigaben", {}).update(
            {"checkmk": {cmk_key(ED, "2.5.0p2"): {"edition": ED, "version": "2.5.0p2",
                                                  "test": {"ok": True, "time": iso(0)}}}, "os": {}}))
        rc, out = self.run_cli("lab-systems")
        self.assertEqual(rc, 0)
        self.assertIn("labor1", out)
        self.assertIn("Checkmk 2.5.0p1", out)
        self.assertIn("OK      Checkmk 2.5.0p2", out)
        rc, out = self.run_cli("os-majors")
        self.assertIn("kunde_a", out)
        self.assertIn("ubuntu 26.04", out)
        self.assertNotIn("os_majors", load_state())               # Anzeige aendert nichts
        rc, out = self.run_cli("-h")
        self.assertIn("labtest checkmk VERSION", out)

    def test_prepare_finds_lab_system(self):
        self.assertEqual(config.find_target(config.load(), "labor1")["role"], "labor")
        self.assertTrue(Path(CONF_FILE).exists())


if __name__ == "__main__":
    unittest.main()


class LabStaysTest(unittest.TestCase):
    """0.6.1: Was im Labor installiert ist, bleibt – bis eine neuere Version kommt oder von Hand zurückgesetzt wird."""
    def setUp(self):
        reset_state()
        self.cfg = base_cfg()
        inv("zentrale", "2.5.0p1")
        add_cmk("2.5.0p1", "freigegeben")

    def test_auto_labtest_never_goes_below_installed_version(self):
        add_cmk("2.5.0p2")                       # z. B. von Hand geladen, älter als im Labor installiert
        inv("labor1", "2.5.0p3")
        upd = FakeUpd(self.cfg, {"labor1": "2.5.0p3"})
        self.assertEqual(LabTest(upd).candidates(), [])
        add_cmk("2.5.0p4")
        self.assertEqual(LabTest(upd).candidates(), [("checkmk", ED, "2.5.0p4")])

    def test_provide_marks_rollback_version_and_reset_loads_it(self):
        upd = FakeUpd(self.cfg, {"labor1": "2.5.0p24"})
        loaded = []

        def fetch(ver, profiles=None):
            loaded.append(ver)
            release.register_checkmk(upd.repo, ED, ver, profiles[0], Path(__file__))
            return {profiles[0]["id"]: "ok"}
        upd.repo.fetch_version = fetch
        upd.repo.ensure_checkmk_repo = lambda p, kind=None: True
        upd.repo.new_checkmk = []
        backs = []

        def back(self_lab, t, target, fetch=True):
            backs.append((target, fetch))
            return True, f"-> {target}"
        with mock.patch.object(Lab, "checkmk_back", back):
            self.assertTrue(LabTest(upd).reset(None, "2.5.0p0"))          # liegt in keinem Repo
        self.assertEqual(loaded, ["2.5.0p0"])
        self.assertEqual(backs, [("2.5.0p0", False)])
        e = entry("2.5.0p0")
        self.assertEqual(e["status"], "bereitgestellt")
        self.assertTrue(release.in_repo1(ED, "2.5.0p0"))
        # kein Release-Kandidat: kein Labortest, nichts in „Wartet auf dich“, keine automatische Freigabe
        inv("labor1", "2.5.0p0")
        self.assertEqual(LabTest(upd).candidates(), [])
        from umc.overview import todo
        self.assertFalse(any("2.5.0p0" in i["text"] for i in todo(self.cfg)))
        self.cfg["release"]["checkmk"]["mode"] = "ungetestet"
        upd.repo.profiles = lambda only_used=True: list(self.cfg["os_profiles"].values())
        with mock.patch.object(Releases, "release_checkmk", side_effect=AssertionError("keine Freigabe erwartet")):
            Releases(upd.repo).auto_release()
        # schon in Repo 2: nichts laden, nichts umstellen
        loaded.clear()
        self.assertTrue(Releases(upd.repo).provide_checkmk("2.5.0p1", [self.cfg["os_profiles"]["ubuntu-noble"]]))
        self.assertEqual(entry("2.5.0p1")["status"], "freigegeben")

    def test_reset_os_downgrades_to_chosen_stand(self):
        upd = FakeUpd(self.cfg, {"labor1": "2.5.0p1"})
        old, prod = "pub-ubuntu-noble-20261201-050000", "pub-ubuntu-noble-20261202-050000"
        upd.repo.cur = {TEST: "pub-ubuntu-noble-20261203-050000", PROD: prod}
        upd.repo.snapshot_packages = lambda p, s: {"openssl": "3.0.1", "nano": "7.2-1", "fehlt": "1"}
        upd._boot_id = lambda t: "b1"
        outs = {"dpkg-query": (0, "openssl 3.0.2\nnano 7.2-1\ncheck-mk-community-2.5.0p1 0.noble"),
                "reboot-required": (1, "")}
        upd.remote.out = lambda t, cmd, tunnel=False, timeout=60: next(
            (v for k, v in outs.items() if k in cmd), (0, ""))
        self.assertTrue(LabTest(upd).reset_os(["labor1"], old))
        run = [r for r in upd.remote.runs if "--allow-downgrades" in r]
        self.assertEqual(len(run), 1)
        self.assertTrue(run[0].endswith("install openssl=3.0.1"))           # nur was abweicht, Checkmk bleibt
        self.assertEqual(upd.repo.published, [(old, TEST), ("pub-ubuntu-noble-20261203-050000", TEST)])  # Repo 1 zurück
        self.assertFalse(LabTest(upd).reset_os(["labor1"], "pub-gibt-es-nicht"))      # Stand weg (Aufbewahrung)

    def test_web_and_cli_args(self):
        from umc import webui
        b = webui.Jobs()._build
        _, a, _ = b(self.cfg, {"cmd": "lab-reset-os", "target": "pub-ubuntu-noble-20261201-050000", "only": ["labor1"]})
        self.assertEqual(a, ["lab-reset-os", "pub-ubuntu-noble-20261201-050000", "--only", "labor1"])
        _, a, _ = b(self.cfg, {"cmd": "provide", "version": "2.5.0p1"})
        self.assertEqual(a, ["provide", "checkmk", "2.5.0p1"])
        for bad in ({"cmd": "lab-reset-os", "target": "produktiv", "only": ["kunde_a"]},
                    {"cmd": "lab-reset-os", "target": "x;rm"}, {"cmd": "provide", "version": "latest"}):
            with self.assertRaises(ValueError):
                b(self.cfg, bad)
