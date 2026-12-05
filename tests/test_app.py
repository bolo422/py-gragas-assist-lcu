import io
import base64
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app import (
    AppState, Handler, LocalServer, ROOT, fetch_catalog, read_catalog,
    run_automation,
)
from automation import Settings
from lcu import Credentials, GAMEFLOW, LcuConnectionError


class StateTests(unittest.TestCase):
    def test_catalog_seed_complete(self):
        catalog = read_catalog(ROOT / "champions.json")
        self.assertEqual(len(catalog["champions"]), 173)
        by_id = {champion["id"]: champion["name"] for champion in catalog["champions"]}
        self.assertEqual(by_id[79], "Gragas")
        self.assertEqual(by_id[805], "Locke")
        self.assertTrue(all(0 < champion_id < 60000 for champion_id in by_id))

    def test_data_dragon_reads_dynamic_version_and_id_keys(self):
        seed = read_catalog(ROOT / "champions.json")["champions"]
        payload = {"data": {str(row["id"]): {"key": str(row["id"]), "name": row["name"]}
                            for row in seed}}
        payload["data"]["62"]["image"] = {"full": "MonkeyKing.png"}
        with patch("app.fetch_json", side_effect=[["16.23.1"], payload]) as fetch:
            result = fetch_catalog()
        self.assertEqual(result["version"], "16.23.1")
        self.assertEqual(len(result["champions"]), 173)
        self.assertEqual(next(champ for champ in result["champions"] if champ["id"] == 62)["image"],
                         "MonkeyKing.png")
        self.assertIn("/cdn/16.23.1/data/pt_BR/champion.json", fetch.call_args_list[1].args[0])

    def test_settings_persist_and_default_off(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = AppState(root)
            self.assertEqual(state.get_settings(), Settings())
            configuration = Settings(auto_pick=True, picks=(79, 64, 103))
            state.save_settings(configuration)
            self.assertEqual(AppState(root).get_settings(), configuration)

    def test_network_failure_preserves_seed_catalog(self):
        with tempfile.TemporaryDirectory() as directory:
            state = AppState(Path(directory))
            with patch("app.fetch_catalog", side_effect=OSError("offline")):
                state._refresh_catalog()
            self.assertEqual(len(state.snapshot()["catalog"]["champions"]), 173)
            self.assertIn("indisponível", state.snapshot()["catalog_status"])

    def test_worker_discovers_new_credentials_after_disconnect(self):
        class StopAfterFourWaits:
            def __init__(self):
                self.waits = 0
            def is_set(self):
                return self.waits >= 4
            def wait(self, seconds):
                self.waits += 1
                return self.is_set()

        state = Mock()
        state.stop = StopAfterFourWaits()
        state.get_settings.return_value = Settings()
        state.lock = threading.RLock()
        state.catalog_loading = False
        first, second = Mock(), Mock()
        first.get.side_effect = ["Lobby", LcuConnectionError("disconnected")]
        second.get.return_value = "Lobby"
        old, new = Credentials(12345, "old"), Credentials(54321, "new")
        with patch("app.discover_credentials", side_effect=[[old], [new]]) as discover:
            with patch("app.LcuClient", side_effect=[first, second]) as construct:
                run_automation(state)
        self.assertEqual(discover.call_count, 2)
        self.assertEqual([call.args[0] for call in construct.call_args_list], [old, new])
        self.assertEqual([call.args[0] for call in state.set_connection.call_args_list],
                         [True, False, True])
        first.get.assert_any_call(GAMEFLOW)
        second.get.assert_any_call(GAMEFLOW)
        first.request.assert_not_called()
        second.request.assert_not_called()


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = AppState(Path(self.temp.name))
        try:
            self.server = LocalServer(0, self.state)
        except OSError as error:
            self.skipTest(f"Loopback indisponível no ambiente: {error}")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        # Some managed execution environments permit binding but prohibit all
        # TCP connects, including to this process. Keep the true socket tests
        # available for normal Windows, and use the memory tests below there.
        try:
            self.get("/api/state")
        except urllib.error.URLError as error:
            if isinstance(error.reason, PermissionError):
                self.skipTest(f"Conexão TCP loopback bloqueada: {error.reason}")
            raise

    def get(self, path):
        with self.opener.open(self.base + path, timeout=3) as response:
            return response.read()

    def post(self, path, body, token=None, origin=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-Gragas-Token"] = token
        if origin:
            headers["Origin"] = origin
        request = urllib.request.Request(self.base + path, method="POST",
                                         data=json.dumps(body).encode(), headers=headers)
        with self.opener.open(request, timeout=3) as response:
            return json.loads(response.read())

    def test_page_api_and_saved_settings(self):
        page = self.get("/").decode("utf-8")
        self.assertIn("Gragas Assist", page)
        self.assertIn(self.server.control_token, page)
        self.assertNotIn("__CONTROL_TOKEN__", page)
        snapshot = json.loads(self.get("/api/state"))
        self.assertEqual(len(snapshot["catalog"]["champions"]), 173)
        config = Settings(auto_pick=True, auto_ban=True,
                          picks=(79, 64, 103), bans=(157, 777, 238))
        result = self.post("/api/settings", config.to_dict(), self.server.control_token, self.base)
        self.assertEqual(result["settings"], config.to_dict())
        self.assertEqual(self.state.get_settings(), config)
        self.assertEqual(AppState(Path(self.temp.name)).get_settings(), config)

    def test_unauthorized_and_invalid_posts_are_rejected(self):
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.post("/api/settings", {"auto_accept": True})
        self.assertEqual(error.exception.code, 403)
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.post("/api/settings", {"picks": [79, 79, 0]}, self.server.control_token, self.base)
        self.assertEqual(error.exception.code, 400)
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.post("/api/settings", {"auto_accept": True}, self.server.control_token, "https://example.com")
        self.assertEqual(error.exception.code, 403)
        self.assertEqual(self.state.get_settings(), Settings())


class MemorySocket:
    def __init__(self, request):
        self.input = request
        self.output = bytearray()

    def makefile(self, mode, *args):
        return io.BytesIO(self.input)

    def sendall(self, data):
        self.output.extend(data)


class HandlerMemoryTests(unittest.TestCase):
    """Exercise the actual HTTP handler without network access."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = AppState(Path(self.temp.name))
        self.token = "test-control-token"
        self.server = SimpleNamespace(
            server_port=8765, state=self.state, control_token=self.token,
            page=(ROOT / "index.html").read_text(encoding="utf-8")
            .replace("__CONTROL_TOKEN__", self.token).encode("utf-8"),
        )

    def exchange(self, method, path, body=None, token=None,
                 host="127.0.0.1:8765", origin=None):
        headers = [
            f"{method} {path} HTTP/1.1",
            f"Host: {host}",
            "Connection: close",
        ]
        payload = b""
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers.extend(("Content-Type: application/json", f"Content-Length: {len(payload)}"))
        if token is not None:
            headers.append(f"X-Gragas-Token: {token}")
        if origin is not None:
            headers.append(f"Origin: {origin}")
        sock = MemorySocket(("\r\n".join(headers) + "\r\n\r\n").encode("ascii") + payload)
        Handler(sock, ("127.0.0.1", 12345), self.server)
        header, _, data = bytes(sock.output).partition(b"\r\n\r\n")
        self.response_headers = header
        return int(header.split(b" ", 2)[1]), data

    def test_real_handler_serves_page_catalog_and_settings(self):
        status, page = self.exchange("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(self.token.encode(), page)
        self.assertNotIn(b"__CONTROL_TOKEN__", page)
        for group in ("pick", "ban"):
            for index in range(3):
                self.assertIn(f'id="{group}-{index}-portrait"'.encode(), page)
        status, body = self.exchange("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(body)["catalog"]["champions"]), 173)
        configuration = Settings(auto_accept=True, auto_pick=True,
                                 picks=(79, 64, 103), bans=(157, 777, 238))
        status, body = self.exchange("POST", "/api/settings", configuration.to_dict(), self.token)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["settings"], configuration.to_dict())
        self.assertEqual(AppState(Path(self.temp.name)).get_settings(), configuration)

    def test_portrait_route_serves_png_and_uses_the_disk_cache(self):
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/"
            "x8AAwMCAO+aM1QAAAAASUVORK5CYII="
        )
        with patch("portraits.download_png", return_value=png) as download:
            status, body = self.exchange("GET", "/api/champion-icon/79.png?v=test")
            self.assertEqual(status, 200)
            self.assertEqual(body, png)
            self.assertIn(b"Content-Type: image/png", self.response_headers)
            self.assertEqual(self.exchange("GET", "/api/champion-icon/79.png"), (200, png))
            self.assertEqual(self.exchange("GET", "/api/champion-icon/999999.png")[0], 404)
            self.assertEqual(self.exchange("GET", "/api/champion-icon/../settings.json")[0], 404)
            self.assertEqual(download.call_count, 1)

    def test_real_handler_rejects_bad_host_origin_token_and_preferences(self):
        status, _ = self.exchange("GET", "/api/state", host="example.com")
        self.assertEqual(status, 403)
        status, _ = self.exchange("POST", "/api/settings", {"auto_pick": True})
        self.assertEqual(status, 403)
        status, _ = self.exchange("POST", "/api/settings", {"auto_pick": True},
                                  self.token, origin="https://example.com")
        self.assertEqual(status, 403)
        status, _ = self.exchange("POST", "/api/settings", {"picks": [79, 79, 0]}, self.token)
        self.assertEqual(status, 400)
        self.assertEqual(self.state.get_settings(), Settings())


if __name__ == "__main__":
    unittest.main()
