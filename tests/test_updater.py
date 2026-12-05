import hashlib
import io
import json
import os
import stat
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import warnings
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

from updater import (
    APP_VERSION, INSTALLED_RELEASE_FILE, INSTALL_LOCK_NAME, LATEST_RELEASE_URL, MAX_ZIP_BYTES, PACKAGE_FILES,
    InstalledVersionChanged, ReleaseAsset, RecoveryRequired, TrustedRedirects,
    UpdateError, UpdateManager, asset_url, check_release, download_release, get_bytes,
    install_package, load_installed_release, newer_than, parse_release, save_installed_release,
    trusted_url, version_tuple,
)
import test_app


def package(version="1.2.0", *, omit=(), extra=(), replace=None):
    files = {
        name: (f'APP_VERSION = "{version}"\n'.encode() if name == "updater.py"
               else f"new {name}\n".encode())
        for name in PACKAGE_FILES if name not in omit
    }
    if replace:
        files.update(replace)
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, content in files.items():
            archive.writestr(zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0)), content)
        for name, content in extra:
            archive.writestr(name, content)
    return output.getvalue(), files


def release_metadata(version="1.2.0", data=None):
    if data is None:
        data, _ = package(version)
    tag = "v" + version
    return {"tag_name": tag, "draft": False, "prerelease": False, "assets": [{
        "name": f"GragasAssist-v{version}.zip", "state": "uploaded",
        "size": len(data), "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
        "browser_download_url": asset_url(tag, version),
    }]}


def release_for(data=None):
    return parse_release(release_metadata(data=data))[1]


class ReleaseTests(unittest.TestCase):
    def test_numeric_versions_and_no_downgrade(self):
        self.assertEqual(version_tuple("v1.10.0"), (1, 10, 0))
        self.assertTrue(newer_than("v1.10.0", "1.9.9"))
        self.assertFalse(newer_than("v1.1.0", "1.1.0"))
        self.assertFalse(newer_than("v1.0.0", "1.1.0"))
        for bad in ("v1.2.0-rc.1", "1.02.0", "v1.2", "latest", "1.2.3.4", None):
            with self.subTest(bad=bad), self.assertRaises(UpdateError):
                version_tuple(bad)
        for version in (APP_VERSION, "1.0.0"):
            metadata = release_metadata(version)
            metadata["assets"] = []  # The old release need not use the current format.
            self.assertEqual(parse_release(metadata), (version, None))

    def test_valid_new_release_uses_only_named_asset(self):
        metadata = release_metadata()
        metadata["assets"].insert(0, {"name": "other.zip", "browser_download_url": "https://example.com/x"})
        version, release = parse_release(metadata)
        self.assertEqual(version, "1.2.0")
        self.assertIsInstance(release, ReleaseAsset)
        self.assertEqual(release.url, asset_url("v1.2.0", "1.2.0"))
        self.assertEqual(release.sha256, metadata["assets"][1]["digest"][7:])

    def test_draft_and_prerelease_refused(self):
        for field in ("draft", "prerelease"):
            metadata = release_metadata()
            metadata[field] = True
            with self.subTest(field=field), self.assertRaises(UpdateError):
                parse_release(metadata)

    def test_unsafe_or_incomplete_asset_refused(self):
        for field, value in (
            ("browser_download_url", "https://attacker.example/GragasAssist-v1.2.0.zip"),
            ("state", "new"), ("size", 0), ("size", True), ("size", MAX_ZIP_BYTES + 1),
            ("digest", None), ("digest", "sha1:" + "a" * 40), ("digest", "sha256:abc"),
            ("name", "source.zip"),
        ):
            metadata = release_metadata()
            metadata["assets"][0][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(UpdateError):
                parse_release(metadata)
        metadata = release_metadata()
        metadata["assets"].append(metadata["assets"][0].copy())
        with self.assertRaises(UpdateError):
            parse_release(metadata)

    def test_checks_official_latest_endpoint_and_handles_missing_release(self):
        with patch("updater.get_bytes", return_value=json.dumps(release_metadata()).encode()) as fetch:
            self.assertEqual(check_release()[0], "1.2.0")
            self.assertEqual(fetch.call_args.args[0], LATEST_RELEASE_URL)
        with patch("updater.get_bytes", side_effect=urllib.error.HTTPError(
                LATEST_RELEASE_URL, 404, "not found", {}, None)):
            self.assertEqual(check_release(), (None, None))
        with patch("updater.get_bytes", return_value=b"invalid json"):
            with self.assertRaises(UpdateError):
                check_release()

    def test_only_github_https_asset_redirects_allowed(self):
        initial = asset_url("v1.2.0", "1.2.0")
        self.assertTrue(trusted_url(initial, initial, download=True))
        self.assertTrue(trusted_url("https://release-assets.githubusercontent.com/assets?id=test", initial, download=True))
        self.assertTrue(trusted_url("https://objects.githubusercontent.com/a/b", initial, download=True))
        for bad in (
            "http://release-assets.githubusercontent.com/a",
            "https://release-assets.githubusercontent.com.evil.example/a",
            "https://user@release-assets.githubusercontent.com/a",
            "https://release-assets.githubusercontent.com:444/a",
            "https://github.com/other/repo/releases/download/v1.2.0/x.zip",
            "https://127.0.0.1/a",
        ):
            with self.subTest(bad=bad):
                self.assertFalse(trusted_url(bad, initial, download=True))
                with self.assertRaises(UpdateError):
                    TrustedRedirects(initial, download=True).redirect_request(
                        urllib.request.Request(initial), None, 302, "Found", {}, bad)
        self.assertFalse(trusted_url("https://objects.githubusercontent.com/a", LATEST_RELEASE_URL, download=False))

    def test_download_requires_exact_size_and_digest(self):
        data, _ = package()
        release = release_for(data)
        with patch("updater.get_bytes", return_value=data) as fetch:
            self.assertEqual(download_release(release), data)
            fetch.assert_called_once_with(release.url, len(data), download=True)
        for corrupt in (data[:-1], data + b"x", b"x" + data[1:]):
            with self.subTest(size=len(corrupt)), patch("updater.get_bytes", return_value=corrupt):
                with self.assertRaises(UpdateError):
                    download_release(release)

    def test_network_reads_are_bounded_and_final_origin_is_validated(self):
        class Response(io.BytesIO):
            def __init__(self, data, url):
                super().__init__(data)
                self.url = url
                self.read_sizes = []

            def geturl(self):
                return self.url

            def read(self, size=-1):
                self.read_sizes.append(size)
                return super().read(size)

        response = Response(b"abcde", LATEST_RELEASE_URL)
        with patch("updater.urllib.request.build_opener") as opener:
            opener.return_value.open.return_value = response
            with self.assertRaises(UpdateError):
                get_bytes(LATEST_RELEASE_URL, 4)
            self.assertEqual(response.read_sizes, [5])
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url, LATEST_RELEASE_URL)
            self.assertEqual(request.get_header("User-agent"), f"GragasAssist/{APP_VERSION}")
        response = Response(b"valid", "https://example.com/not-github")
        with patch("updater.urllib.request.build_opener") as opener:
            opener.return_value.open.return_value = response
            with self.assertRaises(UpdateError):
                get_bytes(LATEST_RELEASE_URL, 100)
            self.assertEqual(response.read_sizes, [])


class PackageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.originals = {name: f"old {name}\n".encode() for name in PACKAGE_FILES}
        self.originals["updater.py"] = f'APP_VERSION = "{APP_VERSION}"\n# old updater\n'.encode()
        for name, content in self.originals.items():
            (self.root / name).write_bytes(content)
        self.personal = {
            "data/settings.json": b'{"auto_pick":true}',
            "data/champions-cache.json": b"my cache",
            "data/champion-icons/79.png": b"my portrait",
            "AGENTS.md": b"local instructions",
            ".git/config": b"local git config",
            "tests/test_app.py": b"local tests",
            "old_auto_accept.py": b"old script",
            "GragasAssist-v1.0.0.zip": b"previous zip",
            "notes.txt": b"personal notes",
        }
        for name, content in self.personal.items():
            path = self.root / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(content)

    def assert_personal_unchanged(self):
        for name, content in self.personal.items():
            self.assertEqual((self.root / name).read_bytes(), content, name)

    def assert_originals_unchanged(self):
        for name, content in self.originals.items():
            self.assertEqual((self.root / name).read_bytes(), content, name)
        self.assert_personal_unchanged()
        self.assertFalse(list(self.root.glob(".gragas-update-*")))

    def test_install_keeps_user_data_and_does_not_execute_download(self):
        data, files = package(replace={"app.py": b"raise AssertionError('must not execute')\n"})
        install_package(self.root, data, "1.2.0")
        for name, content in files.items():
            self.assertEqual((self.root / name).read_bytes(), content)
        self.assert_personal_unchanged()
        self.assertFalse(list(self.root.glob(".gragas-update-*")))

    def test_missing_essential_file_and_mislabeled_version_are_rejected(self):
        cases = [package(omit=("lcu.py",))[0], package(version="1.3.0")[0], b"not a ZIP"]
        for data in cases:
            with self.subTest(size=len(data)), self.assertRaises(UpdateError):
                install_package(self.root, data, "1.2.0")
            self.assert_originals_unchanged()

    def test_extra_paths_cannot_overwrite_personal_files_or_escape_directory(self):
        for name in ("../escape.txt", r"..\escape.txt", "data/settings.json", "/absolute.txt",
                     "C:foo", ".git/config", "AGENTS.md", "APP.PY", "files/", "new-plugin.py"):
            data, _ = package(extra=((name, b"bad"),))
            with self.subTest(name=name), self.assertRaises(UpdateError):
                install_package(self.root, data, "1.2.0")
            self.assert_originals_unchanged()

    def test_new_namespaced_modules_allowed_only_without_local_collision(self):
        name = "gragas_export.py"
        data, _ = package(extra=((name, b"print('new module')\n"),))
        target = self.root / name
        target.write_bytes(b"user script")
        with self.assertRaises(UpdateError):
            install_package(self.root, data, "1.2.0")
        self.assertEqual(target.read_bytes(), b"user script")
        self.assert_originals_unchanged()
        target.unlink()
        install_package(self.root, data, "1.2.0")
        self.assertEqual(target.read_bytes(), b"print('new module')\n")
        self.assert_personal_unchanged()

    def test_process_lock_and_on_disk_version_prevent_conflicting_updates(self):
        data, _ = package()
        lock = self.root / INSTALL_LOCK_NAME
        lock.mkdir()
        with self.assertRaises(UpdateError):
            install_package(self.root, data, "1.2.0")
        self.assertTrue(lock.is_dir())
        lock.rmdir()
        self.assert_originals_unchanged()
        for version in ("1.2.0", "1.3.0"):
            self.originals["updater.py"] = f'APP_VERSION = "{version}"\n'.encode()
            (self.root / "updater.py").write_bytes(self.originals["updater.py"])
            with self.subTest(version=version), self.assertRaises(InstalledVersionChanged):
                install_package(self.root, data, "1.2.0")
            self.assert_originals_unchanged()

    def test_duplicates_symlink_entries_and_crc_failure_refused(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            duplicate, _ = package(extra=(("app.py", b"duplicate"),))
        link = zipfile.ZipInfo("app.py")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        symlink, _ = package(omit=("app.py",), extra=((link, b"../somewhere"),))
        bad_crc, _ = package()
        bad_crc = bad_crc.replace(b"new app.py\n", b"bad app.py\n", 1)
        for data in (duplicate, symlink, bad_crc):
            with self.subTest(size=len(data)), self.assertRaises(UpdateError):
                install_package(self.root, data, "1.2.0")
            self.assert_originals_unchanged()

    def test_nonregular_target_refused_before_replacement(self):
        target = self.root / "index.html"
        target.unlink()
        target.mkdir()
        data, _ = package()
        with self.assertRaises(UpdateError):
            install_package(self.root, data, "1.2.0")
        self.assertTrue(target.is_dir())
        for name, content in self.originals.items():
            if name != target.name:
                self.assertEqual((self.root / name).read_bytes(), content)
        self.assert_personal_unchanged()
        self.assertFalse(list(self.root.glob(".gragas-update-*")))

    def test_rolls_back_if_any_file_replacement_fails(self):
        data, _ = package()
        real_replace = os.replace

        def replace(source, destination):
            if source.parent.name == "files" and source.name == "index.html":
                raise PermissionError("file locked")
            real_replace(source, destination)

        with patch("updater.os.replace", side_effect=replace), self.assertRaises(UpdateError):
            install_package(self.root, data, "1.2.0")
        self.assert_originals_unchanged()

    def test_rollback_removes_files_that_did_not_exist_before(self):
        missing = "automation.py"
        (self.root / missing).unlink()
        data, _ = package()
        real_replace = os.replace

        def replace(source, destination):
            if source.parent.name == "files" and source.name == "index.html":
                raise PermissionError("file locked")
            real_replace(source, destination)

        with patch("updater.os.replace", side_effect=replace), self.assertRaises(UpdateError):
            install_package(self.root, data, "1.2.0")
        self.assertFalse((self.root / missing).exists())
        self.originals.pop(missing)
        self.assert_originals_unchanged()

    def test_recovery_backups_preserved_when_rollback_itself_fails(self):
        data, _ = package()
        real_replace = os.replace

        def replace(source, destination):
            if (source.parent.name == "files" and source.name == "index.html"
                    or source.parent.name == "backup" and source.name == "lcu.py"):
                raise PermissionError("file locked")
            real_replace(source, destination)

        with patch("updater.os.replace", side_effect=replace), self.assertRaises(RecoveryRequired):
            install_package(self.root, data, "1.2.0")
        stage, = (path for path in self.root.glob(".gragas-update-*") if path.name != INSTALL_LOCK_NAME)
        self.assertEqual((stage / "backup/lcu.py").read_bytes(), self.originals["lcu.py"])
        self.assertTrue((self.root / INSTALL_LOCK_NAME).is_dir())
        self.assert_personal_unchanged()


class ManagerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.log = Mock()
        self.manager = UpdateManager(Path(self.temp.name), self.log)
        self.addCleanup(self.join_worker)

    def join_worker(self):
        if self.manager.worker is not None:
            self.manager.worker.join(3)
            self.assertFalse(self.manager.worker.is_alive())

    def test_offline_check_keeps_application_usable(self):
        with patch("updater.check_release", side_effect=OSError("offline")):
            self.assertTrue(self.manager.check())
            self.join_worker()
        state = self.manager.snapshot()
        self.assertEqual(state["status"], "error")
        self.assertEqual(state["current_version"], APP_VERSION)
        self.assertFalse(state["available"])
        self.assertFalse(state["busy"])

    def test_check_and_install_are_serial_and_restart_is_manual(self):
        release = release_for()
        began, finish = threading.Event(), threading.Event()

        def check(current):
            began.set()
            if not finish.wait(3):
                raise TimeoutError("test check was not released")
            return release.version, release

        with patch("updater.check_release", side_effect=check):
            self.assertTrue(self.manager.check())
            try:
                self.assertTrue(began.wait(3))
                self.assertFalse(self.manager.check())
                self.assertFalse(self.manager.install(release.version))
                self.assertTrue(self.manager.snapshot()["busy"])
            finally:
                finish.set()
            self.join_worker()
        self.assertTrue(self.manager.snapshot()["available"])
        self.assertFalse(self.manager.install("1.1.1"))
        began.clear()
        finish.clear()
        data, _ = package()

        def download(asset):
            began.set()
            if not finish.wait(3):
                raise TimeoutError("test install was not released")
            return data

        with patch("updater.download_release", side_effect=download):
            self.assertTrue(self.manager.install(release.version))
            try:
                self.assertTrue(began.wait(3))
                self.assertTrue(self.manager.is_installing())
                self.assertFalse(self.manager.worker.daemon)
                self.assertFalse(self.manager.snapshot()["available"])
                self.assertFalse(self.manager.check())
                self.assertFalse(self.manager.install(release.version))
            finally:
                finish.set()
            self.join_worker()
        state = self.manager.snapshot()
        self.assertEqual(state["status"], "restart_required")
        self.assertTrue(state["restart_required"])
        self.assertFalse(state["available"])
        self.assertEqual(state["current_version"], APP_VERSION)
        self.assertIsNone(state["installed_release"])
        self.assertIn("start.bat", state["detail"])
        self.assertFalse(self.manager.check())
        self.assertFalse(self.manager.install(release.version))
        self.log.assert_called_once()
        expected = {"version": release.version, "tag": release.tag, "sha256": release.sha256}
        self.assertEqual(json.loads((self.manager.data_dir / INSTALLED_RELEASE_FILE).read_text()), expected)
        self.assertIsNone(load_installed_release(self.manager.data_dir, APP_VERSION))
        restarted = UpdateManager(self.manager.root, self.log, current=release.version)
        self.assertEqual(restarted.snapshot()["installed_release"], expected)

    def test_download_error_allows_retry_but_recovery_failure_does_not(self):
        release = release_for()
        with patch("updater.check_release", return_value=(release.version, release)):
            self.assertTrue(self.manager.check())
            self.join_worker()
        with patch("updater.download_release", side_effect=OSError("network failed")):
            self.assertTrue(self.manager.install(release.version))
            self.join_worker()
        self.assertEqual(self.manager.snapshot()["status"], "error")
        self.assertTrue(self.manager.snapshot()["available"])
        with patch("updater.download_release", return_value=b"test"), patch(
                "updater.install_package", side_effect=RecoveryRequired("restore backup")):
            self.assertTrue(self.manager.install(release.version))
            self.join_worker()
        self.assertEqual(self.manager.snapshot()["status"], "recovery_required")
        self.assertFalse(self.manager.snapshot()["available"])
        self.assertFalse(self.manager.check())
        self.assertFalse(self.manager.install(release.version))
        self.assertFalse((self.manager.data_dir / INSTALLED_RELEASE_FILE).exists())

    def test_metadata_uses_custom_data_directory_and_fails_without_masking_install(self):
        data_dir = Path(self.temp.name) / "custom-storage"
        data_dir.mkdir()
        settings = data_dir / "settings.json"
        settings.write_bytes(b"user settings")
        self.manager = UpdateManager(Path(self.temp.name), self.log, data_dir=data_dir)
        data, _ = package()
        release = release_for(data)
        with patch("updater.check_release", return_value=(release.version, release)):
            self.assertTrue(self.manager.check())
            self.join_worker()
        with patch("updater.download_release", return_value=data), patch(
                "updater.save_installed_release", side_effect=PermissionError("read-only data folder")):
            self.assertTrue(self.manager.install(release.version))
            self.join_worker()
        self.assertEqual(self.manager.snapshot()["status"], "restart_required")
        self.assertTrue((self.manager.root / "updater.py").exists())
        self.assertFalse((data_dir / INSTALLED_RELEASE_FILE).exists())
        self.assertEqual(settings.read_bytes(), b"user settings")
        self.assertTrue(any("SHA-256" in call.args[0] for call in self.log.call_args_list))

    def test_installed_hash_only_accepted_for_matching_valid_release(self):
        release = release_for()
        data_dir = Path(self.temp.name) / "record"
        self.assertIsNone(load_installed_release(data_dir, release.version))
        save_installed_release(data_dir, release)
        path = data_dir / INSTALLED_RELEASE_FILE
        self.assertEqual(load_installed_release(data_dir, release.version)["sha256"], release.sha256)
        self.assertIsNone(load_installed_release(data_dir, APP_VERSION))
        original = path.read_bytes()
        # Atomic replacement failure leaves a prior good record intact.
        with patch("updater.os.replace", side_effect=PermissionError("read-only file")):
            with self.assertRaises(OSError):
                save_installed_release(data_dir, release)
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(list(data_dir.glob(".installed-release-*")))
        for invalid in (b"broken JSON", json.dumps({"version": release.version, "tag": "v1.0.0",
                        "sha256": release.sha256}).encode(), json.dumps({"version": release.version,
                        "tag": release.tag, "sha256": "invalid"}).encode()):
            path.write_bytes(invalid)
            self.assertIsNone(load_installed_release(data_dir, release.version))


class UpdateHTTPTests(unittest.TestCase):
    # Reuse the existing in-memory HTTP fixture so loopback network access is
    # not necessary. Redirect the updater root to this test's temporary folder.
    exchange = test_app.HandlerMemoryTests.exchange

    def setUp(self):
        test_app.HandlerMemoryTests.setUp(self)
        self.state.updater.root = Path(self.temp.name)
        self.addCleanup(self.join_worker)

    def join_worker(self):
        worker = self.state.updater.worker
        if worker is not None:
            worker.join(3)
            self.assertFalse(worker.is_alive())

    def test_update_routes_are_authenticated_and_version_checked(self):
        status, body = self.exchange("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["update"]["current_version"], APP_VERSION)
        for path in ("/api/check-update", "/api/install-update"):
            self.assertEqual(self.exchange("POST", path, {"version": "1.2.0"})[0], 403)
            self.assertEqual(self.exchange("POST", path, {}, self.token, origin="https://example.com")[0], 403)
        self.assertEqual(self.exchange("POST", "/api/install-update", {}, self.token)[0], 400)
        self.assertEqual(self.exchange("POST", "/api/install-update", {"version": "1.2.0"}, self.token)[0], 409)
        release = release_for()
        with patch("updater.check_release", return_value=(release.version, release)):
            self.assertEqual(self.exchange("POST", "/api/check-update", {}, self.token)[0], 202)
            self.join_worker()
        self.assertTrue(self.state.snapshot()["update"]["available"])
        self.assertEqual(self.exchange("POST", "/api/install-update", {"version": "1.3.0"}, self.token)[0], 409)
        data, _ = package()
        began, finish = threading.Event(), threading.Event()

        def download(asset):
            began.set()
            if not finish.wait(3):
                raise TimeoutError("test install was not released")
            return data

        with patch("updater.download_release", side_effect=download):
            self.assertEqual(self.exchange("POST", "/api/install-update", {"version": release.version}, self.token)[0], 202)
            try:
                self.assertTrue(began.wait(3))
                self.assertEqual(self.exchange("POST", "/api/shutdown", {}, self.token)[0], 409)
                self.assertEqual(self.exchange("POST", "/api/install-update", {"version": release.version}, self.token)[0], 409)
                self.assertFalse(self.state.stop.is_set())
            finally:
                finish.set()
            self.join_worker()
        self.assertTrue(self.state.snapshot()["update"]["restart_required"])


if __name__ == "__main__":
    unittest.main()
