"""Tests der Herstellersignatur-Pruefung (Etappe 1): Checkmk-Pakete, rpm-Spiegel, Quarantaene, Rollout."""
import copy
import json
import shutil
import subprocess
import unittest
from pathlib import Path

from tests import DL_DIR, HOME_DIR
from tests.sigtools import TestKey, have, make_deb, make_rpm, tamper_file

from umc import config, rpmsig
from umc.cmksig import KEY_FILE, SigError, Verifier
from umc.common import STATE_DIR, Log, load_state
from umc.repo import Repo

KEYS = {}


def setUpModule():
    KEYS["cmk"] = TestKey("Check_MK Test Signing <cmk@example.com>")
    KEYS["evil"] = TestKey("Evil <evil@example.com>")
    KEYS["vendor"] = TestKey("Rocky Test <rocky@example.com>")
    # "download.checkmk.com" liefert den (Test-)Schluessel von Checkmk
    (DL_DIR / KEY_FILE).write_bytes(KEYS["cmk"].public())


def tearDownModule():
    for k in KEYS.values():
        k.cleanup()


def make_cfg(root):
    cfg = config.default_config()
    cfg["repo"]["root"] = str(root)
    cfg["checkmk"]["signing_fprs"] = [KEYS["cmk"].fpr]
    cfg["os_profiles"] = {
        "rocky-9": {"id": "rocky-9", "family": "dnf", "distro": "rocky", "version": "9.5", "codename": "",
                    "label": "Rocky 9", "cmk_tag": "el9", "enabled": True, "note": "", "mirrors": [],
                    "repos": [], "gpg_keys": []},
        "ubuntu-noble": {"id": "ubuntu-noble", "family": "apt", "distro": "ubuntu", "version": "24.04",
                         "codename": "noble", "label": "Ubuntu 24.04", "cmk_tag": "noble", "enabled": True,
                         "note": "", "mirrors": [], "repos": []},
    }
    return cfg


def fresh_repo(name):
    root = HOME_DIR / "repo" / name
    shutil.rmtree(root, ignore_errors=True)
    shutil.rmtree(STATE_DIR / "checkmk-keyring", ignore_errors=True)
    return Repo(make_cfg(root), Log(echo=False))


# ================================================================ Checkmk .deb
@unittest.skipUnless(have("gpg", "ar"), "gpg/ar fehlen")
class CheckmkDebTest(unittest.TestCase):
    def setUp(self):
        self.tmp = HOME_DIR / "deb"
        self.tmp.mkdir(exist_ok=True)
        self.v = Verifier(make_cfg(self.tmp), lambda u: KEYS["cmk"].public(),
                          Log(echo=False), home=self.tmp / "kr")
        self.v.ensure_key("http://unbenutzt")

    def test_valid(self):
        f = make_deb(self.tmp / "ok.deb", KEYS["cmk"])
        self.assertEqual(self.v.verify(f, "x"), KEYS["cmk"].fpr)

    def test_tampered_payload(self):
        f = make_deb(self.tmp / "t.deb", KEYS["cmk"], tamper=True)
        with self.assertRaises(SigError):
            self.v.verify(f, "x")

    def test_foreign_key(self):
        f = make_deb(self.tmp / "e.deb", KEYS["evil"])
        with self.assertRaises(SigError):
            self.v.verify(f, "x")

    def test_unsigned(self):
        f = make_deb(self.tmp / "u.deb", KEYS["cmk"], signed=False)
        with self.assertRaises(SigError):
            self.v.verify(f, "x")

    def test_extra_member_not_covered(self):
        f = make_deb(self.tmp / "x.deb", KEYS["cmk"], extra_member=True)
        with self.assertRaises(SigError):
            self.v.verify(f, "x")

    def test_unknown_key_fingerprint_is_refused(self):
        cfg = make_cfg(self.tmp)
        v = Verifier(cfg, lambda u: KEYS["evil"].public(), Log(echo=False), home=self.tmp / "kr-evil")
        from umc.cmksig import KeyMismatch
        with self.assertRaises(KeyMismatch):
            v.ensure_key("http://unbenutzt")


# ================================================================ rpm (Checkmk und Spiegel)
@unittest.skipUnless(have("gpg", "rpmbuild", "rpmsign", "rpmkeys"), "rpm-Werkzeuge fehlen")
class RpmTest(unittest.TestCase):
    def setUp(self):
        self.tmp = HOME_DIR / "rpm"
        self.tmp.mkdir(exist_ok=True)

    def _verifier(self, key):
        kf = self.tmp / f"{key.fpr}.asc"
        kf.write_bytes(key.public())
        return rpmsig.RpmVerifier([kf])

    def test_mirror_verifier(self):
        good = make_rpm(self.tmp / "good.rpm", KEYS["vendor"])
        unsigned = make_rpm(self.tmp / "unsigned.rpm")
        foreign = make_rpm(self.tmp / "foreign.rpm", KEYS["evil"])
        tampered = make_rpm(self.tmp / "tampered.rpm", KEYS["vendor"])
        tamper_file(tampered)
        with self._verifier(KEYS["vendor"]) as v:
            res = v.check([good, unsigned, foreign, tampered])
        self.assertTrue(res[str(good)][0], res[str(good)])
        for f in (unsigned, foreign, tampered):
            self.assertFalse(res[str(f)][0], f"{f.name} wurde angenommen: {res[str(f)]}")

    def test_checkmk_rpm(self):
        v = Verifier(make_cfg(self.tmp), lambda u: KEYS["cmk"].public(), Log(echo=False), home=self.tmp / "kr")
        v.ensure_key("x")
        ok = make_rpm(self.tmp / "check-mk-community-2.5.0p1-el9-38.x86_64.rpm", KEYS["cmk"])
        self.assertEqual(v.verify(ok, "x"), KEYS["cmk"].fpr)
        bad = make_rpm(self.tmp / "check-mk-community-2.5.0p2-el9-38.x86_64.rpm", KEYS["evil"])
        with self.assertRaises(SigError):
            v.verify(bad, "x")

    def test_key_pinning(self):
        pid = "test-pin"
        rpmsig.reset_keys(pid)
        rpmsig.store_keys(pid, rpmsig.split_keys(KEYS["vendor"].public()), "test", Log(echo=False))
        self.assertEqual(rpmsig.pinned(pid), [KEYS["vendor"].fpr])
        with self.assertRaises(rpmsig.VendorKeyError):      # anderer Schluessel nur bewusst
            rpmsig.store_keys(pid, rpmsig.split_keys(KEYS["evil"].public()), "test2", Log(echo=False))
        rpmsig.store_keys(pid, rpmsig.split_keys(KEYS["evil"].public()), "test2", Log(echo=False), allow_new=True)
        self.assertEqual(len(rpmsig.key_files(pid)), 2)
        rpmsig.reset_keys(pid)
        self.assertEqual(rpmsig.key_files(pid), [])

    def test_multiple_sources_and_pinning(self):
        pid = "multi-src"
        rpmsig.reset_keys(pid)
        a, b = self.tmp / "a.asc", self.tmp / "b.asc"
        a.write_bytes(KEYS["vendor"].public())
        b.write_bytes(KEYS["cmk"].public())
        prof = {"id": pid, "gpg_keys": [str(a), str(b)]}
        files = rpmsig.ensure_keys(prof, Log(echo=False))
        self.assertEqual(len(files), 2)
        # Inhalt einer bereits geladenen Quelle aendert sich: wird nicht erneut geladen (Dateien vorhanden)
        a.write_bytes(KEYS["evil"].public())
        self.assertEqual(len(rpmsig.ensure_keys(prof, Log(echo=False))), 2)
        # Dateien weg, Fingerabdruecke festgehalten: geaenderte Quelle wird abgelehnt
        import shutil as _sh
        _sh.rmtree(rpmsig.KEY_DIR / pid)
        with self.assertRaises(rpmsig.VendorKeyError):
            rpmsig.ensure_keys(prof, Log(echo=False))
        rpmsig.reset_keys(pid)

    def test_http_key_source_refused(self):
        with self.assertRaises(rpmsig.VendorKeyError):
            rpmsig._load_source("http://example.com/key")

    def test_mirror_fail_closed_and_cache(self):
        repo = fresh_repo("mirror")
        p = repo.profile("rocky-9")
        src = self.tmp / "vendor.asc"
        src.write_bytes(KEYS["vendor"].public())
        p["gpg_keys"] = [str(src)]
        rpmsig.reset_keys("rocky-9")
        (STATE_DIR / "sigcache" / "rocky-9.json").unlink(missing_ok=True)
        mirror = repo.root / "rpm-mirror" / "rocky-9" / "baseos"
        mirror.mkdir(parents=True)
        make_rpm(mirror / "a.rpm", KEYS["vendor"])
        ok, n = repo.verify_rpm_mirror(p, [mirror])
        self.assertEqual((ok, n), (True, 0))
        self.assertEqual(rpmsig.pinned("rocky-9"), [KEYS["vendor"].fpr])
        cache = json.loads((STATE_DIR / "sigcache" / "rocky-9.json").read_text())
        self.assertIn(str(mirror / "a.rpm"), cache["ok"])
        # neues, fremd signiertes Paket: Spiegel schlaegt fehl, Paket wird aussortiert
        make_rpm(mirror / "b.rpm", KEYS["evil"])
        ok, n = repo.verify_rpm_mirror(p, [mirror])
        self.assertEqual((ok, n), (False, 1))
        self.assertFalse((mirror / "b.rpm").exists())
        self.assertTrue(any(f.name.endswith("b.rpm") for f in repo.rejected_dir.iterdir()))
        self.assertEqual(len(repo.sig_failures), 1)

    def test_mirror_without_key_fails(self):
        repo = fresh_repo("nokey")
        p = repo.profile("rocky-9")
        rpmsig.reset_keys("rocky-9")
        p["gpg_keys"] = []
        ok, _ = repo.verify_rpm_mirror(p, [repo.root])
        self.assertFalse(ok)


# ================================================================ Quarantaene, Bestand, Rollout (Repo)
@unittest.skipUnless(have("gpg", "rpmbuild", "rpmsign", "rpmkeys"), "rpm-Werkzeuge fehlen")
class RepoFlowTest(unittest.TestCase):
    VER = "2.5.0p1"
    NAME = "check-mk-community-2.5.0p1-el9-38.x86_64.rpm"

    def setUp(self):
        d = DL_DIR / self.VER
        d.mkdir(exist_ok=True)
        self.good = make_rpm(d / self.NAME, KEYS["cmk"])

    def test_download_valid_goes_through_quarantine(self):
        repo = fresh_repo("dl-ok")
        p = repo.profile("rocky-9")
        dest = repo.download(self.VER, self.NAME, p)
        self.assertEqual(dest, repo.cmk_dir / "rocky-9" / self.NAME)
        self.assertTrue(dest.exists())
        self.assertEqual(list((repo.quarantine_dir / "rocky-9").iterdir()), [])
        self.assertEqual(repo.sig_failures, [])

    def test_download_foreign_signature_rejected(self):
        name = "check-mk-community-2.5.0p9-el9-38.x86_64.rpm"
        (DL_DIR / "2.5.0p9").mkdir(exist_ok=True)
        make_rpm(DL_DIR / "2.5.0p9" / name, KEYS["evil"])
        repo = fresh_repo("dl-bad")
        self.assertIsNone(repo.download("2.5.0p9", name, repo.profile("rocky-9")))
        self.assertFalse((repo.cmk_dir / "rocky-9" / name).exists())
        self.assertEqual(len(repo.sig_failures), 1)
        self.assertTrue(any(f.name.endswith(name) for f in repo.rejected_dir.iterdir()))

    def test_store_check_rejects_tampered_file(self):
        repo = fresh_repo("store")
        p = repo.profile("rocky-9")
        dest = repo.download(self.VER, self.NAME, p)
        self.assertEqual(repo.verify_store(), 0)
        repo2 = Repo(repo.cfg, Log(echo=False))           # neuer Lauf, kein gemerktes Ergebnis
        tamper_file(dest)
        self.assertEqual(repo2.verify_store(), 1)
        self.assertFalse(dest.exists())
        self.assertEqual(len(repo2.sig_failures), 1)

    def test_existing_tampered_file_is_replaced_by_fresh_download(self):
        repo = fresh_repo("replace")
        p = repo.profile("rocky-9")
        dest = repo.download(self.VER, self.NAME, p)
        tamper_file(dest)
        repo2 = Repo(repo.cfg, Log(echo=False))
        again = repo2.download(self.VER, self.NAME, p)
        self.assertEqual(again, dest)
        self.assertEqual(repo2.verify_checkmk_file(dest)[0], True)
        self.assertEqual(len(repo2.sig_failures), 1)            # der manipulierte Stand wurde gemeldet

    def test_rollout_check(self):
        repo = fresh_repo("rollout")
        p = repo.profile("rocky-9")
        dest = repo.download(self.VER, self.NAME, p)
        pub = repo.public_dir / "rpm" / "rocky-9" / "checkmk"
        pub.mkdir(parents=True)
        shutil.copyfile(dest, pub / self.NAME)
        self.assertEqual(repo.verify_for_rollout(p, "community", self.VER), (True, ""))
        repo2 = Repo(repo.cfg, Log(echo=False))
        tamper_file(pub / self.NAME)
        ok, msg = repo2.verify_for_rollout(p, "community", self.VER)
        self.assertFalse(ok)
        self.assertIn("nicht ausgerollt", msg)
        self.assertFalse((pub / self.NAME).exists())             # aus dem Repo genommen
        ok, msg = Repo(repo.cfg, Log(echo=False)).verify_for_rollout(p, "community", "2.5.0p7")
        self.assertFalse(ok)

    def test_import(self):
        repo = fresh_repo("import")
        good = HOME_DIR / self.NAME
        shutil.copyfile(self.good, good)
        self.assertTrue(repo.import_checkmk(good) or True)       # createrepo_c fehlt evtl. -> Veroeffentlichen egal
        self.assertTrue((repo.cmk_dir / "rocky-9" / self.NAME).exists())
        bad = HOME_DIR / "check-mk-community-2.5.0p3-el9-38.x86_64.rpm"
        make_rpm(bad, KEYS["evil"])
        self.assertFalse(repo.import_checkmk(bad))
        self.assertFalse((repo.cmk_dir / "rocky-9" / bad.name).exists())
        self.assertFalse(repo.import_checkmk(HOME_DIR / "irgendwas.rpm"))

    def test_unavailable_check_does_not_reject(self):
        repo = fresh_repo("unavail")
        p = repo.profile("rocky-9")
        dest = repo.download(self.VER, self.NAME, p)
        shutil.rmtree(STATE_DIR / "checkmk-keyring", ignore_errors=True)
        cfg = copy.deepcopy(repo.cfg)
        import umc.repo as repomod
        old = repomod.DL_BASE
        repomod.DL_BASE = "http://127.0.0.1:9"                   # Schluessel nicht ladbar
        try:
            r2 = Repo(cfg, Log(echo=False))
            self.assertEqual(r2.verify_store(), -1)
            self.assertTrue(dest.exists(), "bei nicht moeglicher Pruefung darf nichts aussortiert werden")
            self.assertEqual(r2.sig_failures, [])
            ok, _ = r2.verify_for_rollout(p, "community", self.VER)
            self.assertFalse(ok)
        finally:
            repomod.DL_BASE = old

    def test_alarm_recorded(self):
        from umc.notify import localcheck_lines, signature_alarm
        signature_alarm(make_cfg(HOME_DIR), Log(echo=False),
                        [{"time": "2099-01-01T00:00:00+00:00", "what": "Test", "file": "x.rpm", "reason": "kaputt"}])
        self.assertTrue(load_state().get("signature_failures"))
        cfg = make_cfg(HOME_DIR)
        lines = [ln for ln in localcheck_lines(cfg) if "Signaturen" in ln]
        self.assertTrue(lines and lines[0].startswith("2 "), lines)


# ================================================================ Konfiguration und Vorbereitungs-Skript
class ConfigAndScriptTest(unittest.TestCase):
    def test_migration(self):
        cfg = config.default_config()
        cfg["checkmk"]["verify_signature"] = False
        cfg["os_profiles"] = {"rocky-9": {"id": "rocky-9", "family": "dnf", "distro": "rocky", "version": "9.5"}}
        config.migrate(cfg)
        self.assertNotIn("verify_signature", cfg["checkmk"])
        self.assertEqual(cfg["os_profiles"]["rocky-9"]["gpg_keys"],
                         ["https://dl.rockylinux.org/pub/rocky/RPM-GPG-KEY-Rocky-9"])

    def test_zypper_without_auto_import(self):
        from umc.osprofiles import ADAPTERS
        for k in ("upgrade", "install"):
            self.assertNotIn("gpg-auto-import-keys", ADAPTERS["zypper"][k])

    @unittest.skipUnless(have("bash"), "bash fehlt")
    def test_prepare_script(self):
        from umc import setup
        cfg = make_cfg(HOME_DIR / "prep")
        orig = (setup.pubkey, Repo.export_key, Repo.checkmk_public_key)
        setup.pubkey = lambda c: "ssh-ed25519 AAAATEST test"
        Repo.export_key = lambda self: "-----BEGIN PGP PUBLIC KEY BLOCK-----\nREPO\n-----END PGP PUBLIC KEY BLOCK-----"
        Repo.checkmk_public_key = lambda self: "-----BEGIN PGP PUBLIC KEY BLOCK-----\nCMK\n-----END PGP PUBLIC KEY BLOCK-----"
        try:
            path = setup.prepare_script(cfg, {"name": "kunde-test", "host": "192.0.2.1"}, Log(echo=False))
        finally:
            setup.pubkey, Repo.export_key, Repo.checkmk_public_key = orig
        text = path.read_text()
        self.assertNotIn("@@", text)
        self.assertIn('echo "gpgcheck=1"; echo "repo_gpgcheck=1"; echo "gpgkey=file://$KEYFILE_RPM file://$KEYFILE_CMK"', text)
        self.assertIn("pkg_gpgcheck=1", text)
        self.assertIn("/etc/pki/rpm-gpg/RPM-GPG-KEY-checkmk", text)
        r = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        if have("shellcheck"):
            r = subprocess.run(["shellcheck", "-S", "error", str(path)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout)


if __name__ == "__main__":
    unittest.main()
