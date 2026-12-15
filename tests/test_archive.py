"""Tests Etappe 4: Export (tar/tar.gz) und Import mit Signaturpruefung – mit echtem aptly."""
import json
import shutil
import subprocess
import tarfile
import unittest
from pathlib import Path

from tests import HOME_DIR
from tests.sigtools import have, make_rpm
from tests.test_release import cmk_deb, fresh, legacy_setup, new_os_stand, setUpModule, tearDownModule  # noqa: F401

from umc import archive, keys, release
from umc.common import Log
from umc.keys import PROD, TEST
from umc.release import Releases, cmk_key, data
from umc.repo import Repo


def prepared(name):
    """Freigabe-Repo mit OS-Stand und Checkmk 2.5.0p1, Test-Repo mit 2.5.0p2 und neuerem OS-Stand."""
    repo = fresh(name)
    p, snap1 = legacy_setup(repo)
    Releases(repo).migrate()
    cmk_deb("2.5.0p2")
    repo.fetch_version("2.5.0p2", [p])
    snap2 = new_os_stand(repo, p, "1.1", "20261202-050000")
    return repo, p, snap1, snap2


def members(path):
    with tarfile.open(path, "r:*") as t:
        return {m.name.split("/", 1)[1]: m for m in t.getmembers() if "/" in m.name}


def repack(src, dest, change):
    """Archiv entpacken, veraendern (change(top)), wieder packen."""
    work = HOME_DIR / "repack"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir()
    with tarfile.open(src, "r:*") as t:
        t.extractall(work, filter="data")
    top = next(work.iterdir())
    change(top)
    with tarfile.open(dest, "w") as t:
        t.add(top, arcname=top.name)
    return dest


@unittest.skipUnless(have("aptly", "gpg", "dpkg-deb"), "aptly/gpg/dpkg-deb fehlen")
class ExportTest(unittest.TestCase):
    def test_export_freigabe_contains_only_released_and_is_signed(self):
        repo, p, snap1, snap2 = prepared("exp")
        out = archive.Exporter(repo).export(PROD, fmt="tar.gz", by="test")
        self.assertTrue(out and out.name.startswith("updatemanager-freigabe-") and out.name.endswith(".tar.gz"))
        m = members(out)
        for f in ("README.txt", "manifest.json", "manifest.json.asc", "SHA256SUMS", "SHA256SUMS.asc",
                  "keys/repo-freigabe.asc", "repo/ubuntu/dists/noble/Release", "repo/ubuntu/dists/noble/InRelease",
                  "repo/checkmk/dists/noble/Release"):
            self.assertIn(f, m)
        names = " ".join(m)
        self.assertIn("check-mk-community-2.5.0p1", names)
        self.assertNotIn("check-mk-community-2.5.0p2", names)          # nur im Test-Repo
        self.assertNotIn("repo/test/", names)
        with tarfile.open(out, "r:*") as t:
            top = t.getnames()[0].split("/")[0]
            man = json.loads(t.extractfile(f"{top}/manifest.json").read())
        self.assertEqual(man["repo"], "freigabe")
        self.assertEqual(man["key"]["fpr"], keys.fpr(repo.cfg, PROD))
        self.assertEqual([c["version"] for c in man["checkmk"]], ["2.5.0p1"])
        self.assertEqual(man["checkmk"][0]["status"], "freigegeben")
        self.assertEqual(man["os"][0]["snapshot"], snap1)
        self.assertEqual(archive.list_exports(repo)[0]["name"], out.name)

    def test_export_test_repo_profile_and_only_checkmk(self):
        repo, p, snap1, snap2 = prepared("exp2")
        out = archive.Exporter(repo).export(TEST, profile="ubuntu-noble", only_checkmk=True, fmt="tar")
        self.assertTrue(out.name.endswith("-ubuntu-noble-checkmk.tar"))
        names = " ".join(members(out))
        self.assertIn("check-mk-community-2.5.0p2", names)
        self.assertNotIn("repo/ubuntu/", names)
        with self.assertRaises(ValueError):
            archive.Exporter(repo).export(TEST, profile="gibt-es-nicht")

    def test_keeps_last_exports(self):
        repo, *_ = prepared("exp3")
        d = archive.export_dir(repo)
        d.mkdir(parents=True, exist_ok=True)
        for i in range(7):
            (d / f"updatemanager-freigabe-x-2026120{i}-000000.tar").write_bytes(b"x")
        archive.Exporter(repo)._prune()
        self.assertEqual(len(archive.list_exports(repo)), archive.KEEP_EXPORTS)

    def test_apt_metadata_helpers(self):
        rel = "Origin: x\nSHA256:\n 0123 10 main/binary-amd64/Packages\n abcd 5 main/binary-amd64/Packages.gz\nDate: y\n"
        self.assertEqual(archive.release_sha256(rel), {"main/binary-amd64/Packages": ("0123", 10),
                                                       "main/binary-amd64/Packages.gz": ("abcd", 5)})
        pk = "Package: a\nFilename: pool/a.deb\nSHA256: 11\n\nPackage: b\nFilename: pool/b.deb\nSHA256: 22\n"
        self.assertEqual(archive.packages_entries(pk), [("pool/a.deb", "11"), ("pool/b.deb", "22")])


@unittest.skipUnless(have("aptly", "gpg", "dpkg-deb"), "aptly/gpg/dpkg-deb fehlen")
class ImportTest(unittest.TestCase):
    def setUp(self):
        self.repo, self.p, self.snap1, self.snap2 = prepared("imp-src")
        self.out = archive.Exporter(self.repo).export(PROD, fmt="tar.gz")
        self.tout = archive.Exporter(self.repo).export(TEST, fmt="tar")
        keep = HOME_DIR / "archives"
        keep.mkdir(exist_ok=True)
        self.out = Path(shutil.copy(self.out, keep / self.out.name))
        self.tout = Path(shutil.copy(self.tout, keep / self.tout.name))

    def target(self, name):
        """Zweiter Update-Server mit denselben Schluesseln (Wiederherstellung) – leeres Repo."""
        repo = Repo(self.repo.cfg, Log(echo=False))
        repo.cfg["repo"]["root"] = str(HOME_DIR / "rel" / name)
        shutil.rmtree(repo.root, ignore_errors=True)
        (Path(repo.cfg["repo"]["root"])).mkdir(parents=True)
        from umc.common import HOME, STATE_DIR
        (HOME / "conf" / "aptly.conf").unlink(missing_ok=True)
        (STATE_DIR / "state.json").unlink(missing_ok=True)
        repo = Repo(repo.cfg, Log(echo=False))
        Releases(repo).migrate()
        return repo

    def test_import_into_test_repo(self):
        repo = self.target("imp-a")
        self.assertTrue(archive.Importer(repo).run(self.out, TEST))
        p = repo.profile("ubuntu-noble")
        self.assertIn("2.5.0p1", repo.repo_versions(p, TEST))
        cur = repo.current_snapshot(p, TEST)
        self.assertTrue(cur and cur.startswith("pub-ubuntu-noble-"))
        self.assertEqual(data()["os"]["ubuntu-noble"][cur]["status"], "neu")
        rc, out = repo.aptly("snapshot", "show", "-with-packages", cur, mutating=False, quiet=True)
        self.assertIn("hallo_1.0_amd64", out)

    def test_import_freigabe_releases_directly(self):
        repo = self.target("imp-b")
        self.assertTrue(archive.Importer(repo).run(self.out, PROD, comment="aus Zentrale"))
        p = repo.profile("ubuntu-noble")
        self.assertIn("2.5.0p1", repo.repo_versions(p, PROD))
        e = data()["checkmk"][cmk_key("community", "2.5.0p1")]
        self.assertEqual(e["status"], "freigegeben")
        self.assertEqual(e["release"]["comment"], "aus Zentrale")
        cur = repo.current_snapshot(p, PROD)
        self.assertEqual(data()["os"]["ubuntu-noble"][cur]["status"], "freigegeben")

    def test_test_export_cannot_go_into_freigabe(self):
        repo = self.target("imp-c")
        self.assertFalse(archive.Importer(repo).run(self.tout, PROD))
        self.assertTrue(archive.Importer(repo).run(self.tout, TEST))
        self.assertIn("2.5.0p2", repo.repo_versions(repo.profile("ubuntu-noble"), TEST))

    def test_tampered_os_package_is_rejected(self):
        def change(top):
            deb = next((top / "repo" / "ubuntu" / "pool").rglob("*.deb"))
            deb.write_bytes(deb.read_bytes() + b"x")
        bad = repack(self.out, HOME_DIR / "archives" / "bad-os.tar", change)
        repo = self.target("imp-d")
        log = repo.log
        self.assertFalse(archive.Importer(repo).run(bad, TEST))
        p = repo.profile("ubuntu-noble")
        self.assertEqual(repo.current_snapshot(p, TEST), None)
        self.assertIn("2.5.0p1", repo.repo_versions(p, TEST))      # Checkmk-Teil war in Ordnung
        self.assertGreater(log.errors, 0)

    def test_tampered_manifest_and_untrusted_key(self):
        def change(top):
            m = json.loads((top / "manifest.json").read_text())
            m["by"] = "jemand anderes"
            (top / "manifest.json").write_text(json.dumps(m))
        bad = repack(self.out, HOME_DIR / "archives" / "bad-man.tar", change)
        repo = self.target("imp-e")
        self.assertFalse(archive.Importer(repo).run(bad, TEST))
        self.assertEqual(repo.repo_versions(repo.profile("ubuntu-noble"), TEST), [])
        # fremder Schluessel (anderer Update-Server): ohne ausdruecklichen Fingerabdruck kein Vertrauen
        fpr = keys.fpr(repo.cfg, PROD)
        other = dict(repo.cfg, repo=dict(repo.cfg["repo"], gpg_key="", test_gpg_key=""))
        work = HOME_DIR / "trust"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir()
        top = archive._safe_extract(self.out, work)
        kf = sorted((top / "keys").glob("repo-*.asc"))
        got, why = archive.verify_signature(other, top / "manifest.json.asc", top / "manifest.json", kf)
        self.assertIsNone(got)
        self.assertIn("nicht vertraut", why)
        got, _ = archive.verify_signature(other, top / "manifest.json.asc", top / "manifest.json", kf, [fpr])
        self.assertEqual(got, fpr)
        self.assertFalse(archive.Importer(repo).run(self.out, TEST, trust="kein-fingerabdruck"))

    def test_unsafe_archive_is_refused(self):
        evil = HOME_DIR / "archives" / "evil.tar"
        with tarfile.open(evil, "w") as t:
            info = tarfile.TarInfo("x/../../boese.txt")
            info.size = 0
            t.addfile(info)
        repo = self.target("imp-f")
        self.assertFalse(archive.Importer(repo).run(evil, TEST))
        self.assertFalse((HOME_DIR / "rel" / "boese.txt").exists())


@unittest.skipUnless(have("aptly", "gpg", "createrepo_c", "rpmbuild", "rpmkeys"), "rpm-Werkzeuge fehlen")
class RpmExportImportTest(unittest.TestCase):
    def test_rpm_stand_roundtrip_with_vendor_signature(self):
        from tests.sigtools import TestKey
        from umc import rpmsig
        vendor = TestKey("Rocky Test <rocky@example.com>")
        try:
            repo = fresh("rpm-exp")
            repo.cfg["os_profiles"]["rocky-9"] = {
                "id": "rocky-9", "family": "dnf", "distro": "rocky", "version": "9.5", "codename": "",
                "label": "Rocky", "cmk_tag": "el9", "enabled": True, "note": "", "mirrors": [],
                "repos": [{"name": "baseos", "url": "x"}], "gpg_keys": []}
            keys.ensure_test_key(repo.cfg, repo.log)
            rpmsig.store_keys("rocky-9", rpmsig.split_keys(vendor.public()), "test", repo.log, allow_new=True)
            p = repo.profile("rocky-9")
            snap = "20261201-050000"
            d = repo.pub(TEST) / "rpm" / "rocky-9" / "snapshots" / snap / "baseos"
            d.mkdir(parents=True)
            make_rpm(d / "hallo-1-38.noarch.rpm", key=vendor, name="hallo")
            subprocess.run(["createrepo_c", "-q", str(d)], check=True)
            self.assertTrue(repo._sign_repomd(d.parent, TEST))
            self.assertTrue(repo._rpm_switch(p, snap, TEST))
            release.register_os(repo, "rocky-9", snap)
            self.assertTrue(Releases(repo).release_os("rocky-9", snap, allow_untested=True))
            out = archive.Exporter(repo).export(PROD, profile="rocky-9", fmt="tar")
            names = members(out)
            self.assertIn("repo/rpm/rocky-9/current", names)
            self.assertTrue(names["repo/rpm/rocky-9/current"].issym())
            self.assertTrue(any(n.endswith("hallo-1-38.noarch.rpm") for n in names))
            # Import ins Test-Repo desselben Servers: neuer Stand, mit Test-Schluessel signiert
            self.assertTrue(archive.Importer(repo).run(out, TEST))
            cur = repo.current_snapshot(p, TEST)
            self.assertNotEqual(cur, snap)
            md = repo.pub(TEST) / "rpm" / "rocky-9" / "snapshots" / cur / "baseos" / "repodata" / "repomd.xml"
            self.assertTrue(keys.verify_detached(repo.cfg, TEST, md))
        finally:
            vendor.cleanup()


if __name__ == "__main__":
    unittest.main()
