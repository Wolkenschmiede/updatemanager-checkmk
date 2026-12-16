"""Tests Etappe 4: Weboberfläche – Freigabe-Läufe, Regeln, Labor-Systeme, Upload und Export-Download."""
import http.client
import json
import shutil
import threading
import unittest

from tests import HOME_DIR  # noqa: F401
from tests.test_labtest import add_cmk, add_os, base_cfg, inv, reset_state

from umc import config, webui
from umc.common import CONF_FILE


class ReleaseArgsTest(unittest.TestCase):
    def setUp(self):
        self.cfg = base_cfg()
        self.jobs = webui.Jobs()

    def args(self, **body):
        return self.jobs._build(self.cfg, body)

    def test_release_revoke_test_result_labtest(self):
        t, a, c = self.args(cmd="release", stream="checkmk", version="2.5.0p2", comment="passt", untested=True)
        self.assertEqual(a, ["release", "checkmk", "2.5.0p2", "--edition", "community", "--ohne-test",
                             "--kommentar", "passt"])
        self.assertIn("ohne Test", t)
        self.assertEqual(c, [])
        _, a, _ = self.args(cmd="release", stream="os", profile_id="ubuntu-noble",
                            snapshot="pub-ubuntu-noble-20261202-050000")
        self.assertEqual(a, ["release", "os", "ubuntu-noble", "pub-ubuntu-noble-20261202-050000"])
        _, a, _ = self.args(cmd="revoke", stream="os", profile_id="ubuntu-noble", comment="Fehler")
        self.assertEqual(a, ["revoke", "os", "ubuntu-noble", "--kommentar", "Fehler"])
        _, a, _ = self.args(cmd="test-result", stream="checkmk", version="2.5.0p2", ok=False, comment="Agent kaputt")
        self.assertEqual(a[:4], ["test-result", "checkmk", "2.5.0p2", "fehler"])
        _, a, _ = self.args(cmd="labtest", stream="checkmk", version="2.5.0p2", from_production=True, dry_run=True)
        self.assertEqual(a, ["labtest", "checkmk", "2.5.0p2", "--produktiv", "--dry-run"])
        _, a, _ = self.args(cmd="labtest", stream="offen")
        self.assertEqual(a, ["labtest"])
        _, a, _ = self.args(cmd="auto-release", stream="checkmk")
        self.assertEqual(a, ["auto-release"])

    def test_lab_reset(self):
        t, a, _ = self.args(cmd="lab-reset")
        self.assertEqual(a, ["lab-reset", "vorher"])
        self.assertIn("Stand vor dem letzten Labortest", t)
        _, a, _ = self.args(cmd="lab-reset", target="2.5.0p24", only=["labor1"])
        self.assertEqual(a, ["lab-reset", "2.5.0p24", "--only", "labor1"])
        for body in ({"cmd": "lab-reset", "target": "2.5; reboot"}, {"cmd": "lab-reset", "only": ["kunde_a"]}):
            with self.assertRaises(ValueError, msg=str(body)):
                self.args(**body)

    def test_invalid_values_are_refused(self):
        for body in ({"cmd": "release", "stream": "checkmk", "version": "2.5; rm -rf /"},
                     {"cmd": "release", "stream": "os", "profile_id": "../etc"},
                     {"cmd": "release", "stream": "checkmk", "version": "2.5.0p2", "comment": "a\nb"},
                     {"cmd": "test-result", "stream": "checkmk", "version": "2.5.0p2", "ok": True},
                     {"cmd": "release", "stream": "x"},
                     {"cmd": "repo-import", "upload": "../../etc/passwd"},
                     {"cmd": "repo-import", "upload": "0123456789ab/x.tar"},
                     {"cmd": "repo-import", "upload": "0123456789ab/../../x.tar"},
                     {"cmd": "release", "stream": "checkmk", "version": "2.5.0p2", "edition": "gibtsnicht"}):
            with self.assertRaises(ValueError, msg=str(body)):
                self.args(**body)

    def test_export_and_imports_with_upload(self):
        _, a, _ = self.args(cmd="repo-export", repo="test", profile_id="ubuntu-noble", only_checkmk=True,
                            format="tar")
        self.assertEqual(a, ["repo-export", "--repo", "test", "--format", "tar", "--profile", "ubuntu-noble",
                             "--nur-checkmk"])
        up = webui.upload_dir(self.cfg)
        up.mkdir(parents=True, exist_ok=True)
        f = up / "0123456789ab" / "check-mk-community-2.5.0p2_0.noble_amd64.deb"
        f.parent.mkdir(exist_ok=True)
        f.write_bytes(b"x")
        tok = "0123456789ab/" + f.name
        _, a, c = self.args(cmd="checkmk-import", upload=tok, repo="freigabe", comment="selbst getestet")
        self.assertEqual(a, ["checkmk-import", str(f), "--repo", "freigabe", "--kommentar", "selbst getestet"])
        self.assertEqual(c, [str(f)])
        _, a, _ = self.args(cmd="repo-import", upload=tok, trust="ab" * 20)
        self.assertEqual(a[-2:], ["--schluessel", "AB" * 20])
        with self.assertRaises(ValueError):
            self.args(cmd="repo-import", upload=tok, trust="123")


class SettingsTest(unittest.TestCase):
    def test_apply_release_settings(self):
        cfg = base_cfg()
        webui.apply_release_settings(cfg, {
            "release": {"checkmk": {"mode": "nach_test", "wait_days": "2"},
                        "os": {"mode": "ungetestet", "wait_days": 0, "ohne_labor": "ungetestet"},
                        "major_manual": False, "os_profile": {"ubuntu-noble": {"mode": "manuell"}}},
            "retention": {"test": {"checkmk_versions": 5, "os_snapshots": 4, "max_age_days": 10}},
            "labtest": {"auto": False, "web_check": False},
            "notify": {"remind_days": 7, "os_major": False, "os_latest": {"ubuntu": "26.04", "debian": "14"}}})
        self.assertEqual(cfg["release"]["checkmk"], {"mode": "nach_test", "wait_days": 2})
        self.assertFalse(cfg["release"]["major_manual"])
        self.assertEqual(cfg["release"]["os_profile"]["ubuntu-noble"]["mode"], "manuell")
        self.assertEqual(cfg["retention"]["test"], {"checkmk_versions": 5, "os_snapshots": 4, "max_age_days": 10})
        self.assertFalse(cfg["labtest"]["auto"])
        self.assertEqual(cfg["notify"]["remind_days"], 7)
        self.assertEqual(cfg["notify"]["os_latest"], {"debian": "14"})      # nur Abweichungen speichern
        for bad in ({"release": {"checkmk": {"mode": "immer"}}}, {"release": {"os": {"ohne_labor": "nach_test"}}},
                    {"release": {"os_profile": {"gibtsnicht": {"mode": "manuell"}}}},
                    {"retention": {"freigabe": {"os_snapshots": 0}}}, {"notify": {"os_latest": {"ubuntu": "neu"}}},
                    {"release": {"checkmk": {"wait_days": 999}}}):
            with self.assertRaises(ValueError, msg=str(bad)):
                webui.apply_release_settings(base_cfg(), bad)

    def test_system_from_channel_and_lab(self):
        cfg = base_cfg()
        c = webui._system_from({"name": "kunde_b", "host": "10.0.0.5", "channel": "sofort"}, cfg)
        self.assertEqual(c["channel"], "sofort")
        with self.assertRaises(ValueError):
            webui._system_from({"name": "kunde_b", "host": "10.0.0.5", "channel": "irgendwas"}, cfg)
        with self.assertRaises(ValueError):                     # Name schon vom Labor belegt
            webui._system_from({"name": "labor1", "host": "10.0.0.5"}, cfg)
        lab = webui._system_from({"name": "labor2", "host": "10.0.9.2", "site": "labor",
                                  "api_url": "https://10.0.9.2/labor/check_mk/api/1.0", "api_user": "automation"},
                                 cfg, lab=True)
        self.assertEqual(lab["role"], "labor")
        self.assertNotIn("channel", lab)
        self.assertTrue(lab["api_secret_file"].endswith("labor-labor2-secret"))
        m = webui._system_from({"name": "zentrale", "host": "10.0.0.1", "site": "zentrale"}, cfg,
                               current=dict(cfg["master"], channel="sofort"), master=True)
        self.assertEqual(m["channel"], "sofort")                 # Kanal bleibt, wenn nicht mitgeschickt


class ViewTest(unittest.TestCase):
    def test_releases_view_while_busy(self):
        reset_state()
        cfg = base_cfg()
        inv("zentrale", "2.5.0p1")
        inv("kunde_a", "2.5.0p1")
        inv("labor1", "2.5.0p1")
        add_cmk("2.5.0p1", "freigegeben")
        add_cmk("2.5.0p2", "test_ok", test={"ok": True, "time": "2026-12-14T05:00:00+00:00", "by": "labortest"})
        add_os("ubuntu-noble", "pub-ubuntu-noble-20261202-050000")
        v = webui.releases_view(cfg, busy=True)
        self.assertEqual([e["version"] for e in v["checkmk"]], ["2.5.0p2", "2.5.0p1"])
        e = v["checkmk"][0]
        self.assertEqual(e["gets"], ["kunde_a", "zentrale"])
        self.assertIn("Freigabe (von Hand)", e["next"])
        self.assertEqual(v["os"][0]["entries"][0]["label"], "02.12.2026 05:00")
        self.assertTrue(v["os"][0]["lab"])
        self.assertEqual(v["labs"][0]["name"], "labor1")
        self.assertIn("nach_test", v["modes"])
        self.assertEqual(webui._releases_open(), 2)


class HttpTest(unittest.TestCase):
    """Echter Server: Upload in Blöcken, Export herunterladen und löschen, Labor-System anlegen."""

    @classmethod
    def setUpClass(cls):
        cls.cfg = base_cfg()
        cls.cfg["repo"]["root"] = str(HOME_DIR / "web-repo")
        config.save(cls.cfg)
        webui.Handler.app = webui.App()
        cls.srv = webui.Server(("127.0.0.1", 0), webui.Handler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.tok = webui.Handler.app.sessions.create("tester", 1)
        cls.csrf = webui.Handler.app.sessions.get(cls.tok)["csrf"]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        CONF_FILE.unlink(missing_ok=True)

    def req(self, method, path, body=None, headers=None, raw=False):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=30)
        h = {"Cookie": f"{webui.COOKIE}={self.tok}", "X-CSRF-Token": self.csrf}
        h.update(headers or {})
        data = body if isinstance(body, (bytes, type(None))) else json.dumps(body).encode()
        if data is not None and "Content-Type" not in h:
            h["Content-Type"] = "application/json"
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        payload = r.read()
        return r.status, (payload if raw else json.loads(payload or b"{}")), dict(r.getheaders())

    def test_upload_download_delete_and_labs(self):
        blob = bytes(range(256)) * 9000          # > 2 MB, also mehrere Bloecke
        st, d, _ = self.req("POST", "/api/upload", blob,
                            {"X-Filename": "check-mk-community-2.5.0p9_0.noble_amd64.deb",
                             "Content-Type": "application/octet-stream"})
        self.assertEqual(st, 200, d)
        f = webui.upload_dir(self.cfg) / d["upload"]
        self.assertEqual(f.read_bytes(), blob)
        self.assertEqual(f.name, "check-mk-community-2.5.0p9_0.noble_amd64.deb")     # Name bleibt (Import erkennt ihn)
        st, d, _ = self.req("POST", "/api/upload", b"x", {"X-Filename": "boese.sh"})
        self.assertEqual(st, 400)
        st, d, _ = self.req("POST", "/api/upload", b"x", {"X-Filename": "a.deb", "X-CSRF-Token": "falsch"})
        self.assertEqual(st, 403)
        # Export herunterladen / loeschen
        from umc import archive
        from umc.repo import Repo
        from umc.common import Log
        ex = archive.export_dir(Repo(self.cfg, Log(echo=False)))
        ex.mkdir(parents=True, exist_ok=True)
        name = "updatemanager-freigabe-host-20261215-100000.tar.gz"
        (ex / name).write_bytes(b"archiv")
        st, body, hdr = self.req("GET", f"/api/exports/{name}", raw=True)
        self.assertEqual((st, body), (200, b"archiv"))
        self.assertIn("attachment", hdr["Content-Disposition"])
        self.assertIn(self.req("GET", "/api/exports/..%2F..%2Fetc%2Fpasswd", raw=True)[0], (400, 404))
        self.assertEqual(self.req("GET", "/api/exports/passwd", raw=True)[0], 400)
        self.assertEqual(self.req("DELETE", f"/api/exports/{name}")[0], 200)
        self.assertFalse((ex / name).exists())
        # Labor-System anlegen, aendern, loeschen
        st, d, _ = self.req("POST", "/api/labs", {"name": "labor9", "host": "10.0.9.9", "site": "labor"})
        self.assertEqual(st, 200, d)
        self.assertEqual(config.find_lab(config.load(), "labor9")["role"], "labor")
        st, d, _ = self.req("PUT", "/api/labs/labor9", {"name": "labor9", "host": "10.0.9.10", "site": "labor",
                                                        "enabled": False})
        self.assertEqual(config.find_lab(config.load(), "labor9")["host"], "10.0.9.10")
        st, d, _ = self.req("GET", "/api/systems/labor9")
        self.assertEqual((st, d["role"]), (200, "labor"))
        self.assertEqual(self.req("DELETE", "/api/labs/labor9")[0], 200)
        self.assertIsNone(config.find_lab(config.load(), "labor9"))
        # Regeln speichern und Seite laden
        st, d, _ = self.req("PUT", "/api/releases/settings", {"notify": {"remind_days": 5}})
        self.assertEqual(st, 200, d)
        self.assertEqual(config.load()["notify"]["remind_days"], 5)
        st, d, _ = self.req("GET", "/api/releases")
        self.assertEqual(st, 200, d)
        self.assertIn("rules", d)
        shutil.rmtree(webui.upload_dir(self.cfg), ignore_errors=True)


if __name__ == "__main__":
    unittest.main()


class TodoHostErrorsTest(unittest.TestCase):
    """Wartet auf dich: Fehler, die nur an der Vorprüfung lagen, verschwinden nach einer erfolgreichen Vorprüfung."""
    def setUp(self):
        reset_state()
        self.cfg = base_cfg()

    def _state(self, failure_msg, check_ok, check_after=True):
        from umc.common import update_state
        t_fail, t_check = ("2026-12-15T09:45:10+01:00", "2026-12-16T10:40:00+01:00")
        if not check_after:
            t_fail, t_check = t_check, t_fail

        def fn(s):
            s["hosts"] = {"kunde_a": {"os": {"time": t_fail, "ok": False, "msg": failure_msg}}}
            s["preflight"] = {"kunde_a": {"time": t_check, "ok": check_ok, "msg": "alles in Ordnung"}}
        update_state(fn)

    def texts(self):
        from umc.overview import todo
        return [i["text"] for i in todo(self.cfg)]

    def test_preflight_failure_is_resolved_by_later_check(self):
        self._state("Vorprüfung: Uhrzeit weicht um 2196 s ab (NTP prüfen)", True)
        self.assertNotIn("kunde_a: letzter Lauf mit Fehler", self.texts())

    def test_preflight_failure_stays_if_check_failed_or_older(self):
        self._state("Vorprüfung: Uhrzeit weicht um 2196 s ab (NTP prüfen)", False)
        self.assertIn("kunde_a: letzter Lauf mit Fehler", self.texts())
        self._state("Vorprüfung: Uhrzeit weicht um 2196 s ab (NTP prüfen)", True, check_after=False)
        self.assertIn("kunde_a: letzter Lauf mit Fehler", self.texts())

    def test_real_update_failure_stays_until_next_successful_run(self):
        self._state("Paket-Update fehlgeschlagen (rc 100)", True)
        self.assertIn("kunde_a: letzter Lauf mit Fehler", self.texts())

    def test_refresh_job_and_cli(self):
        t, a = webui.Jobs().build_args(self.cfg, {"cmd": "refresh"})
        self.assertEqual(a, ["refresh"])
        self.assertIn("Aktualisieren", t)
