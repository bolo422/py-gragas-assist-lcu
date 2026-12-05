import base64
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from portraits import CDRAGON_ICONS, DDRAGON, PortraitCache


# A tiny PNG fixture; these tests do not need access to external CDNs.
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/"
    "x8AAwMCAO+aM1QAAAAASUVORK5CYII="
)


class PortraitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name) / "icons"
        self.cache = PortraitCache(self.directory)

    @patch("portraits.download_png", return_value=PNG)
    def test_official_filename_and_persistent_cache(self, download):
        # Wukong's Data Dragon filename is not the displayed champion name.
        result = self.cache.get(62, "16.23.1", "MonkeyKing.png")
        self.assertEqual(result, PNG)
        download.assert_called_once_with(
            f"{DDRAGON}/cdn/16.23.1/img/champion/MonkeyKing.png"
        )
        self.assertEqual((self.directory / "16.23.1" / "62.png").read_bytes(), PNG)
        self.assertEqual(PortraitCache(self.directory).get(62, "16.23.1", "MonkeyKing.png"), PNG)
        self.assertEqual(download.call_count, 1)

    @patch("portraits.download_png", return_value=PNG)
    def test_numeric_id_for_seed_catalog_without_filenames(self, download):
        self.assertEqual(self.cache.get(79, "snapshot 2026-12-05"), PNG)
        download.assert_called_once_with(f"{CDRAGON_ICONS}/79.png")
        self.assertTrue((self.directory / "latest" / "79.png").is_file())

    @patch("portraits.download_png", side_effect=[OSError("offline"), PNG])
    def test_community_dragon_fallback(self, download):
        self.assertEqual(self.cache.get(79, "16.23.1", "Gragas.png"), PNG)
        self.assertEqual([call.args[0] for call in download.call_args_list], [
            f"{DDRAGON}/cdn/16.23.1/img/champion/Gragas.png",
            f"{CDRAGON_ICONS}/79.png",
        ])

    def test_previous_version_available_when_new_version_is_offline(self):
        with patch("portraits.download_png", return_value=PNG):
            self.cache.get(79, "16.23.1", "Gragas.png")
        with patch("portraits.download_png", side_effect=OSError("offline")):
            self.assertEqual(self.cache.get(79, "16.23.2", "Gragas.png"), PNG)

    @patch("portraits.download_png", return_value=PNG)
    def test_untrusted_version_and_filename_cannot_change_target_path_or_host(self, download):
        self.assertEqual(self.cache.get(79, "../../other", "https://evil/Gragas.png"), PNG)
        download.assert_called_once_with(f"{CDRAGON_ICONS}/79.png")
        self.assertTrue((self.directory / "latest" / "79.png").is_file())
        self.assertIsNone(self.cache.get(-1, "16.23.1"))

    @patch("portraits.download_png", return_value=b"not an image")
    def test_invalid_response_is_never_cached(self, download):
        self.assertIsNone(self.cache.get(79, "16.23.1", "Gragas.png"))
        self.assertFalse((self.directory / "16.23.1" / "79.png").exists())


if __name__ == "__main__":
    unittest.main()
