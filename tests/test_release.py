"""Tests Etappe 2: Test-Repo und Freigabe-Repo mit echtem aptly (und createrepo_c für rpm)."""
import base64
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

from tests import DL_DIR, HOME_DIR
from tests.sigtools import TestKey, have, make_real_deb, make_rpm, plain_deb, signed_by

from umc import config, keys, release
from umc.cmksig import KEY_FILE
from umc.common import HOME, STATE_DIR, Log, load_state, update_state
from umc.keys import PROD, TEST
from umc.release import Releases, cmk_key, data
from umc.repo import Repo

K = {}


def setUpModule():
    K["cmk"] = TestKey("Check_MK Test Signing <cmk@example.com>")
    (DL_DIR / KEY_FILE).write_bytes(K["cmk"].public())


def tearDownModule():
    K["cmk"].cleanup()


def cfg_for(root):
    cfg = config.default_config()
    cfg["repo"]["root"] = str(root)
    cfg["checkmk"]["signing_fprs"] = [K["cmk"].fpr]
    cfg["os_profiles"] = {
        "ubuntu-noble": {"id": "ubuntu-noble", "family": "apt", "distro": "ubuntu", "version": "24.04",
                         "codename": "noble", "label": "Ubuntu 24.04", "cmk_tag": "noble", "enabled": True,
                         "note": "", "mirrors": [{"dist": "noble", "url": "http://x", "components": ["main"]}],
                         "repos": []},
    }
    cfg["master"].update({"name": "zentrale", "host": "10.0.0.1", "site": "zentrale"})
    return cfg


def fresh(name):
    root = HOME_DIR / "rel" / name
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    (HOME / "conf" / "aptly.conf").unlink(missing_ok=True)
    (STATE_DIR / "state.json").unlink(missing_ok=True)
    shutil.rmtree(STATE_DIR / "checkmk-keyring", ignore_errors=True)
    cfg = cfg_for(root)
    log = Log(echo=False)
    keys.create(cfg, PROD, log)
    return Repo(cfg, log)


def cmk_deb(ver, payload="1"):
    d = DL_DIR / ver
    d.mkdir(exist_ok=True)
    return make_real_deb(d / f"check-mk-community-{ver}_0.noble_amd64.deb", K["cmk"],
                         f"check-mk-community-{ver}", payload=payload)


def set_master(ver):
    update_state(lambda s: s.setdefault("inventory", {}).update(
        {"zentrale": {"profile": "ubuntu-noble", "checkmk": f"{ver}.community", "edition": "community"}}))


def legacy_setup(repo):
    """Zustand wie vor 0.4.7: ein Repo (= Freigabe), OS-Stand und Checkmk 2.5.0p1 veröffentlicht."""
    p = repo.profile("ubuntu-noble")
    src = HOME_DIR / "rel" / "os-1.deb"
    plain_deb(src, "hallo", "1.0")
    repo.aptly("repo", "create", "-distribution=noble", "os-src", quiet=True)
    repo.aptly("repo", "add", "os-src", str(src), quiet=True)
    snap = "pub-ubuntu-noble-20261201-050000"
    repo.aptly("snapshot", "create", snap, "from", "repo", "os-src", quiet=True)
    assert repo.publish_snapshot(p, snap, PROD)
    f = cmk_deb("2.5.0p1")
    dest = repo.cmk_dir / "ubuntu-noble" / f.name
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(f, dest)
    repo.aptly("repo", "create", "-distribution=noble", "-component=main", "checkmk-noble", quiet=True)
    repo.aptly("repo", "add", "checkmk-noble", str(dest), quiet=True)
    repo.aptly("publish", "repo", *repo._gpg(PROD), "-architectures=amd64", "-distribution=noble",
               "checkmk-noble", "checkmk", quiet=True)
    set_master("2.5.0p1")
    return p, snap


def new_os_stand(repo, p, ver, stamp):
    src = HOME_DIR / "rel" / f"os-{ver}.deb"
    plain_deb(src, "hallo", ver)
    repo.aptly("repo", "add", "os-src", str(src), quiet=True)
    snap = f"pub-ubuntu-noble-{stamp}"
    repo.aptly("snapshot", "create", snap, "from", "repo", "os-src", quiet=True)
    assert repo.publish_snapshot(p, snap, TEST)
    release.register_os(repo, p["id"], snap)
    return snap


@unittest.skipUnless(have("aptly", "gpg", "dpkg-deb", "ar"), "aptly/gpg/dpkg-deb fehlen")
class AptReleaseFlow(unittest.TestCase):
    def test_full_flow(self):
        repo = fresh("flow")
        p, snap1 = legacy_setup(repo)
        pub = repo.public_dir
        rel = Releases(repo)

        # ---- Umstellung: altes Repo = Freigabe-Repo, Test-Repo entsteht, Inhalt gilt als freigegeben
        self.assertTrue(rel.migrate())
        test_fpr, prod_fpr = keys.fpr(repo.cfg, TEST), keys.fpr(repo.cfg, PROD)
        self.assertTrue(test_fpr and prod_fpr and test_fpr != prod_fpr)
        # ab 0.5.1: Freigegebenes liegt nur in Repo 2, Repo 1 ist leer (aber gueltig veroeffentlicht)
        self.assertIsNone(repo.current_snapshot(p, TEST))
        self.assertEqual(repo.published_snapshot(p, TEST), "")             # leer, nicht "nicht lesbar"
        self.assertEqual(repo.current_snapshot(p, PROD), snap1)
        # Menue/Weboberflaeche zeigen nach der Umstellung nichts mehr in Repo 1 (gemerkter Stand aufgefrischt)
        from umc.overview import repo_listing, snapshots_now
        self.assertEqual(snapshots_now(repo.cfg, repo)[p["id"]], {"test": None, "freigabe": snap1})
        self.assertEqual([x for x in repo_listing(repo.cfg, repo)["repo1"] if x["kind"] == "os"], [])
        self.assertEqual(repo.repo_versions(p, PROD), ["2.5.0p1"])
        self.assertEqual(repo.repo_versions(p, TEST), [])
        self.assertEqual(repo.available_versions(p, TEST), ["2.5.0p1"])      # Labor/Sofort sehen beide Repos
        self.assertTrue(load_state().get("repo1_nur_neues"))
        self.assertTrue(signed_by(pub / "ubuntu/dists/noble/InRelease", prod_fpr))
        self.assertTrue(signed_by(pub / "test/ubuntu/dists/noble/InRelease", test_fpr))
        self.assertTrue(signed_by(pub / "test/checkmk/dists/noble/InRelease", test_fpr))
        self.assertFalse(signed_by(pub / "test/checkmk/dists/noble/InRelease", prod_fpr))
        self.assertEqual(data()["checkmk"][cmk_key("community", "2.5.0p1")]["status"], "freigegeben")

        # ---- neue Checkmk-Version: nur ins Test-Repo
        cmk_deb("2.5.0p2")
        res = repo.fetch_version("2.5.0p2", [p])
        self.assertEqual(res, {"ubuntu-noble": "ok"})
        self.assertEqual(repo.repo_versions(p, TEST), ["2.5.0p2"])
        self.assertEqual(repo.repo_versions(p, PROD), ["2.5.0p1"])
        self.assertTrue(any("2.5.0p2" in f.name for f in repo.published_checkmk_files(p, TEST)))
        self.assertFalse(any("2.5.0p2" in f.name for f in repo.published_checkmk_files(p, PROD)))
        self.assertIn(("community", "2.5.0p2"), repo.new_checkmk)

        # ---- Regel 'manuell': keine automatische Freigabe; ohne Test nur bewusst
        self.assertEqual(rel.auto_release(), [])
        self.assertFalse(rel.release_checkmk("community", "2.5.0p2"))
        self.assertTrue(rel.set_test("checkmk", cmk_key("community", "2.5.0p2"), True, comment="Labor ok"))
        self.assertTrue(rel.release_checkmk("community", "2.5.0p2", comment="passt"))
        self.assertEqual(repo.repo_versions(p, PROD), ["2.5.0p1", "2.5.0p2"])
        self.assertEqual(repo.repo_versions(p, TEST), [])                   # mit der Freigabe aus Repo 1 entfernt
        self.assertFalse(any("2.5.0p2" in f.name for f in repo.published_checkmk_files(p, TEST)))
        self.assertEqual(repo.verify_for_rollout(p, "community", "2.5.0p2", TEST), (True, ""))   # Labor: aus Repo 2
        self.assertEqual(repo.fetch_version("2.5.0p2", [p]), {"ubuntu-noble": "ok"})          # kein neuer Download
        self.assertEqual(repo.repo_versions(p, TEST), [])
        self.assertTrue(signed_by(pub / "checkmk/dists/noble/InRelease", prod_fpr))
        proto = pub / "freigaben" / "checkmk-community-2.5.0p2.json"
        self.assertTrue(keys.verify_detached(repo.cfg, PROD, proto))
        self.assertEqual(json.loads(proto.read_text())["release"]["comment"], "passt")

        # ---- Freigabe nur fuer genau die getestete Datei
        cmk_deb("2.5.0p3", payload="original")
        repo.fetch_version("2.5.0p3", [p])
        rel.set_test("checkmk", cmk_key("community", "2.5.0p3"), True)
        other = cmk_deb("2.5.0p3", payload="andere Datei, auch signiert")
        shutil.copyfile(other, repo.cmk_dir / "ubuntu-noble" / other.name)
        r2 = Repo(repo.cfg, Log(echo=False))
        self.assertFalse(Releases(r2).release_checkmk("community", "2.5.0p3"))
        self.assertNotIn("2.5.0p3", r2.repo_versions(p, PROD))

        # ---- Freigabe zurueckziehen
        self.assertTrue(rel.revoke_checkmk("community", "2.5.0p2", comment="Fehler beim Kunden"))
        self.assertEqual(repo.repo_versions(p, PROD), ["2.5.0p1"])
        self.assertNotIn("2.5.0p2", repo.repo_versions(p, TEST))            # Zurueckgezogenes kommt nicht zurueck

        # ---- Regel 'ungetestet' mit Wartezeit 0: automatische Freigabe – Major bleibt manuell
        repo.cfg["release"]["checkmk"] = {"mode": "ungetestet", "wait_days": 0}
        cmk_deb("2.5.0p4")
        repo.fetch_version("2.5.0p4", [p])
        cmk_deb("2.6.0p1")
        repo.fetch_version("2.6.0p1", [p])
        done = rel.auto_release()
        self.assertIn("Checkmk 2.5.0p4", done)
        self.assertNotIn("Checkmk 2.6.0p1", done)
        self.assertTrue(data()["checkmk"][cmk_key("community", "2.6.0p1")].get("major"))
        self.assertIn("2.5.0p4", repo.repo_versions(p, PROD))
        self.assertNotIn("2.5.0p4", repo.repo_versions(p, TEST))

        # ---- Wartezeit
        repo.cfg["release"]["checkmk"] = {"mode": "ungetestet", "wait_days": 2}
        cmk_deb("2.5.0p5")
        repo.fetch_version("2.5.0p5", [p])
        self.assertNotIn("Checkmk 2.5.0p5", rel.auto_release())

        # ---- OS: neuer Stand nur im Test-Repo, Zusammenfassung, Freigabe, Rueckzug
        snap2 = new_os_stand(repo, p, "1.1", "20261202-050000")
        e = data()["os"]["ubuntu-noble"][snap2]
        self.assertEqual(e["status"], "neu")
        self.assertEqual(e["summary"]["base"], snap1)
        self.assertGreaterEqual(e["summary"]["added"] + e["summary"]["changed"], 1)
        self.assertEqual(rel.auto_release(), [])          # nach_test ohne Labor -> manuell
        self.assertFalse(rel.release_os("ubuntu-noble", snap2))
        self.assertTrue(rel.release_os("ubuntu-noble", snap2, allow_untested=True, comment="selbst geprüft"))
        self.assertEqual(repo.current_snapshot(p, PROD), snap2)
        self.assertIsNone(repo.current_snapshot(p, TEST))                    # Repo 1 jetzt leer
        self.assertTrue(signed_by(pub / "test/ubuntu/dists/noble/InRelease", test_fpr))
        self.assertTrue(signed_by(pub / "ubuntu/dists/noble/InRelease", prod_fpr))
        self.assertTrue(keys.verify_detached(repo.cfg, PROD, pub / "freigaben" / f"os-ubuntu-noble-{snap2}.json"))
        self.assertTrue(rel.revoke_os("ubuntu-noble"))
        self.assertEqual(repo.current_snapshot(p, PROD), snap1)

        # ---- OS ohne Labor, Regel ungetestet
        repo.cfg["release"]["os"]["ohne_labor"] = "ungetestet"
        repo.cfg["release"]["os"]["wait_days"] = 0
        snap3 = new_os_stand(repo, p, "1.2", "20261203-050000")
        self.assertIn(f"ubuntu-noble {snap3}", rel.auto_release())
        self.assertEqual(repo.current_snapshot(p, PROD), snap3)
        self.assertIsNone(repo.current_snapshot(p, TEST))

        # ---- Aufbewahrung je Repo
        repo.cfg["retention"]["test"].update({"checkmk_versions": 1, "os_snapshots": 1, "max_age_days": 0})
        repo.cfg["retention"]["freigabe"].update({"checkmk_versions": 2, "os_snapshots": 2, "max_age_days": 0})
        Releases(repo).cleanup_all()
        tv, pv = repo.repo_versions(p, TEST), repo.repo_versions(p, PROD)
        self.assertEqual(tv, ["2.6.0p1"])                      # neueste im Test-Repo
        self.assertIn("2.5.0p1", pv)                           # Master-Version bleibt immer
        self.assertIn("2.5.0p4", pv)
        for f in repo.checkmk_files(p):                        # Ablage: nur, was ein Repo noch braucht
            self.assertIn(f["version"], set(tv) | set(pv))
        self.assertIn(repo.current_snapshot(p, PROD), repo.snapshots(p, TEST))
        self.assertLessEqual(len(repo.snapshots(p, TEST)), 3)

    def test_manual_import_to_freigabe(self):
        repo = fresh("import")
        p, _ = legacy_setup(repo)
        Releases(repo).migrate()
        f = HOME_DIR / "rel" / "check-mk-community-2.5.0p8_0.noble_amd64.deb"
        make_real_deb(f, K["cmk"], "check-mk-community-2.5.0p8")
        self.assertTrue(repo.import_checkmk(f, target=PROD, comment="im Labor von Hand getestet"))
        self.assertIn("2.5.0p8", repo.repo_versions(p, PROD))
        e = data()["checkmk"][cmk_key("community", "2.5.0p8")]
        self.assertEqual(e["status"], "freigegeben")
        self.assertTrue(e["test"]["ok"])
        bad = HOME_DIR / "rel" / "check-mk-community-2.5.0p9_0.noble_amd64.deb"
        evil = TestKey("Evil <e@x>")
        make_real_deb(bad, evil, "check-mk-community-2.5.0p9")
        evil.cleanup()
        self.assertFalse(repo.import_checkmk(bad, target=PROD))
        self.assertNotIn("2.5.0p9", repo.repo_versions(p, TEST))


@unittest.skipUnless(have("createrepo_c", "gpg", "rpmbuild", "rpmsign"), "rpm-Werkzeuge fehlen")
class RpmReleaseFlow(unittest.TestCase):
    def test_rpm_snapshot_release_signs_separately(self):
        repo = fresh("rpm")
        repo.cfg["os_profiles"]["rocky-9"] = {
            "id": "rocky-9", "family": "dnf", "distro": "rocky", "version": "9.5", "codename": "", "label": "Rocky",
            "cmk_tag": "el9", "enabled": True, "note": "", "mirrors": [], "repos": [{"name": "baseos", "url": "x"}]}
        keys.ensure_test_key(repo.cfg, repo.log)
        p = repo.profile("rocky-9")
        snap = "20261201-050000"
        d = repo.pub(TEST) / "rpm" / "rocky-9" / "snapshots" / snap / "baseos"
        d.mkdir(parents=True)
        make_rpm(d / "a.rpm", name="hallo")
        subprocess.run(["createrepo_c", "-q", str(d)], check=True)
        self.assertTrue(repo._sign_repomd(d.parent, TEST))
        self.assertTrue(repo._rpm_switch(p, snap, TEST))
        release.register_os(repo, "rocky-9", snap)
        self.assertTrue(Releases(repo).release_os("rocky-9", snap, allow_untested=True))
        md_t = d / "repodata" / "repomd.xml"
        md_p = repo.pub(PROD) / "rpm" / "rocky-9" / "snapshots" / snap / "baseos" / "repodata" / "repomd.xml"
        self.assertTrue(signed_by(md_p, keys.fpr(repo.cfg, PROD), detached=f"{md_p}.asc"))
        self.assertTrue(signed_by(md_t, keys.fpr(repo.cfg, TEST), detached=f"{md_t}.asc"))
        self.assertEqual(repo.current_snapshot(p, PROD), snap)
        # Repo 1 ist danach leer, aber als gueltiges, signiertes Repo erreichbar
        self.assertIsNone(repo.current_snapshot(p, TEST))
        self.assertNotIn("leer", repo.snapshots(p, TEST))
        md_e = repo.pub(TEST) / "rpm" / "rocky-9" / "current" / "baseos" / "repodata" / "repomd.xml"
        self.assertTrue(signed_by(md_e, keys.fpr(repo.cfg, TEST), detached=f"{md_e}.asc"))


@unittest.skipUnless(have("aptly", "gpg", "dpkg-deb"), "aptly/gpg/dpkg-deb fehlen")
class FirstStandTest(unittest.TestCase):
    def test_first_os_stand_is_released_automatically(self):
        """Neue Installation: ohne Repo 2 könnte kein System Pakete laden – der erste Stand geht direkt hinein."""
        repo = fresh("first")
        Releases(repo).migrate()
        p = repo.profile("ubuntu-noble")
        src = HOME_DIR / "rel" / "first.deb"
        plain_deb(src, "hallo", "1.0")
        repo.aptly("repo", "create", "-distribution=noble", "os-src", quiet=True)
        repo.aptly("repo", "add", "os-src", str(src), quiet=True)
        snap = "pub-ubuntu-noble-20261210-050000"
        repo.aptly("snapshot", "create", snap, "from", "repo", "os-src", quiet=True)
        self.assertTrue(repo.publish_snapshot(p, snap, TEST))
        release.register_os(repo, p["id"], snap)
        self.assertIsNone(repo.current_snapshot(p, PROD))
        done = Releases(repo).auto_release()
        self.assertIn(f"ubuntu-noble {snap} (erster Stand)", done)
        self.assertEqual(repo.current_snapshot(p, PROD), snap)
        self.assertIsNone(repo.current_snapshot(p, TEST))
        self.assertEqual(data()["os"]["ubuntu-noble"][snap]["release"]["mode"], "erststand")


# ================================================================ Kanaele, Tunnel, Planung, Vorbereitung
class ChannelTest(unittest.TestCase):
    def test_tunnel_port_by_channel(self):
        from umc.remote import Remote
        cfg = cfg_for(HOME_DIR)
        r = Remote(cfg, Log(echo=False))
        a = r.ssh_args({"name": "k", "host": "h", "channel": "freigabe"}, tunnel=True)
        self.assertIn(f"3142:127.0.0.1:{cfg['repo']['listen_port']}", a)
        self.assertNotIn("3143:127.0.0.1:8081", a)                           # nur Repo 2
        for t in ({"name": "k", "host": "h", "channel": "sofort"}, {"name": "l", "host": "h", "role": "labor"}):
            a = r.ssh_args(t, tunnel=True)
            self.assertIn(f"3142:127.0.0.1:{cfg['repo']['listen_port']}", a)   # Repo 2 ...
            self.assertIn("3143:127.0.0.1:8081", a)                           # ... und Repo 1

    def test_nginx_has_both_repos(self):
        from umc.setup import nginx_conf_text
        t = nginx_conf_text(cfg_for(HOME_DIR))
        self.assertIn("listen 127.0.0.1:8081", t)
        self.assertIn("location /test/ { return 404; }", t)

    def test_master_never_newer_than_remote_sites(self):
        from umc.updates import Updater

        class FakeRepo:
            def repo_versions(self, prof, kind):
                return ["2.5.0p2"] if kind == TEST else ["2.5.0p1"]

            def available_versions(self, prof, kind):
                return ["2.5.0p1", "2.5.0p2"] if kind == TEST else ["2.5.0p1"]
        cfg = cfg_for(HOME_DIR)
        upd = Updater(cfg, Log(echo=False), None, None, FakeRepo())
        prof = cfg["os_profiles"]["ubuntu-noble"]
        states = {
            "kunde": {"t": {"name": "kunde", "channel": "freigabe"}, "prof": prof, "ver": "2.5.0p1", "info": {}},
            "zentrale": {"t": {"name": "zentrale", "channel": "sofort", "role": "master"}, "prof": prof,
                         "ver": "2.5.0p1", "info": {}},
        }
        plan = {"patches": {}, "catchup": {}, "blocked": []}
        for n, st in states.items():
            bp = upd._best_patch(st)
            if bp:
                plan["patches"][n] = bp
        self.assertEqual(plan["patches"], {"zentrale": "2.5.0p2"})
        upd._cap_master(plan, states, {"name": "zentrale"})
        self.assertEqual(plan["patches"], {})
        self.assertTrue(any("nicht neuer als die Remote Sites" in b for b in plan["blocked"]))

    def test_save_plan_replaces_stale_plan(self):
        """Übersicht 'Checkmk-Update für N Site(s)': nach Sync/Aktualisieren aus Repo 2 neu berechnet, nicht vom letzten Lauf."""
        from umc.overview import next_run_text
        from umc.updates import Updater

        class EmptyRepo:
            def repo_versions(self, prof, kind):
                return []

            def available_versions(self, prof, kind):
                return []

            def all_versions(self, kind):
                return []
        cfg = cfg_for(HOME_DIR)
        cfg["customers"] = [{"name": "kunde_a", "host": "10.0.0.30", "site": "kunde_a", "enabled": True}]
        inv = {n: {"profile": "ubuntu-noble", "label": "Ubuntu 24.04", "checkmk": "2.5.0", "edition": None}
               for n in ("zentrale", "kunde_a")}

        def seed(st):
            st["inventory"] = inv
            st["checkmk_plan"] = {"patches": {"zentrale": "2.5.0p24", "kunde_a": "2.5.0p24"}, "catchup": {}}
        update_state(seed)
        self.assertIn("Checkmk-Update für 2 Site(s)", next_run_text(cfg))
        Updater(cfg, Log(echo=False), None, None, EmptyRepo()).save_plan()
        self.assertEqual(load_state()["checkmk_plan"]["patches"], {})
        self.assertNotIn("Checkmk-Update", next_run_text(cfg))

    @unittest.skipUnless(have("gpg", "bash"), "gpg/bash fehlen")
    def test_prepare_script_keys_per_channel(self):
        from umc import setup
        repo = fresh("prep")
        keys.ensure_test_key(repo.cfg, repo.log)
        orig = (setup.pubkey, Repo.checkmk_public_key)
        setup.pubkey = lambda c: "ssh-ed25519 AAAATEST test"
        Repo.checkmk_public_key = lambda self: "-----BEGIN PGP PUBLIC KEY BLOCK-----\nCMK\n-----END PGP PUBLIC KEY BLOCK-----"
        try:
            res = {}
            for ch in ("freigabe", "sofort"):
                path = setup.prepare_script(repo.cfg, {"name": f"k-{ch}", "host": "192.0.2.1", "channel": ch},
                                            Log(echo=False))
                text = path.read_text()
                self.assertNotIn("@@", text)
                ring = re.search(r"base64 -d > \"\$KEYFILE_APT\" <<'GPG'\n(.*?)\nGPG", text, re.S).group(1)
                out = subprocess.run(["gpg", "--batch", "--with-colons", "--import-options", "show-only", "--import"],
                                     input=base64.b64decode(ring), capture_output=True).stdout.decode()
                res[ch] = {ln.split(":")[9] for ln in out.splitlines() if ln.startswith("fpr")}
                self.assertIn(f'WITH_REPO1="{1 if ch == "sofort" else 0}"', text)       # Repo 1 nur bei Sofort/Labor
                self.assertIn('TEST_TUNNEL_PORT="3143"', text)
                self.assertIn("URIs: $REPO1/$ID", text)
                self.assertEqual(subprocess.run(["bash", "-n", str(path)]).returncode, 0)
                if have("shellcheck"):
                    sc = subprocess.run(["shellcheck", "-S", "error", str(path)], capture_output=True, text=True)
                    self.assertEqual(sc.returncode, 0, sc.stdout)
        finally:
            setup.pubkey, Repo.checkmk_public_key = orig
        prod, test = keys.fpr(repo.cfg, PROD), keys.fpr(repo.cfg, TEST)
        self.assertIn(prod, res["freigabe"])
        self.assertNotIn(test, res["freigabe"])                 # Kanal Freigabe vertraut dem Test-Repo nicht
        self.assertEqual(res["sofort"], {prod, test})

    def test_policy_and_migration_of_config(self):
        cfg = config.default_config()
        cfg["repo"]["keep_snapshots"] = 45
        config.migrate(cfg)
        self.assertNotIn("keep_snapshots", cfg["repo"])
        self.assertEqual(cfg["retention"]["freigabe"]["os_snapshots"], 45)
        cfg["release"]["os_profile"]["rocky-9"] = {"mode": "ungetestet"}
        self.assertEqual(config.release_policy(cfg, "rocky-9")["mode"], "ungetestet")
        self.assertEqual(config.release_policy(cfg, "ubuntu-noble")["mode"], "nach_test")
        self.assertEqual(config.release_policy(cfg, "checkmk")["mode"], "manuell")


class SnapshotsNowTest(unittest.TestCase):
    """Leeres Repo 1 darf nicht durch einen veralteten gemerkten Stand überdeckt werden."""

    def test_empty_vs_unreadable(self):
        from unittest import mock
        from umc import overview
        cfg = {"os_profiles": {"u": {"id": "u", "family": "apt"}}}

        class R:
            def __init__(self, v):
                self.v = v

            def published_snapshot(self, p, kind):
                return self.v[kind]
        cache = {"repo_snapshots": {"u": {"test_current": "alt", "current": "alt"}}}
        with mock.patch.object(overview, "load_state", return_value=cache):
            self.assertEqual(overview.snapshots_now(cfg, R({TEST: "", PROD: "neu"}))["u"],
                             {"test": None, "freigabe": "neu"})
            self.assertEqual(overview.snapshots_now(cfg, R({TEST: None, PROD: None}))["u"],
                             {"test": "alt", "freigabe": "alt"})              # aptly belegt -> gemerkter Stand
            self.assertEqual(overview.snapshots_now(cfg, R({TEST: "x", PROD: "y"}), busy=True)["u"],
                             {"test": "alt", "freigabe": "alt"})


if __name__ == "__main__":
    unittest.main()
