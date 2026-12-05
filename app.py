"""Gragas Assist: a dependency-free, loopback-only web application."""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import socket
import threading
import time
import urllib.request
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from automation import AutomationEngine, Settings
from lcu import CHAMPION_SUMMARY, GAMEFLOW, LcuClient, LcuError, discover_credentials
from portraits import DDRAGON, PortraitCache, valid_icon_name
from updater import APP_VERSION, UpdateManager


ROOT = Path(__file__).resolve().parent
DEFAULT_PORT = 8765


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                         encoding="utf-8")
    os.replace(temporary, path)


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def make_catalog(champions: list[dict], version: str, source: str) -> dict:
    by_id: dict[int, dict] = {}
    for champion in champions:
        try:
            champion_id = int(champion["id"])
            name = champion["name"]
            if champion_id > 0 and isinstance(name, str) and name.strip():
                entry = {"id": champion_id, "name": name.strip()}
                image = champion.get("image")
                if isinstance(image, dict):
                    image = image.get("full")
                if valid_icon_name(image):
                    entry["image"] = image
                by_id[champion_id] = entry
        except (KeyError, ValueError, TypeError):
            continue
    # A partial/corrupt download must not replace the complete cached roster.
    if len(by_id) < 100:
        raise ValueError("Catálogo de campeões incompleto.")
    return {
        "version": version,
        "source": source,
        "champions": sorted(by_id.values(), key=lambda item: item["name"].casefold()),
    }


def read_catalog(path: Path) -> dict:
    data = read_json(path)
    return make_catalog(data["champions"], data["version"], data["source"])


def fetch_json(url: str):
    request = urllib.request.Request(url, headers={"User-Agent": f"GragasAssist/{APP_VERSION}"})
    with urllib.request.urlopen(request, timeout=8) as response:
        data = response.read(4 * 1024 * 1024 + 1)
        if len(data) > 4 * 1024 * 1024:
            raise ValueError("Resposta de catálogo muito grande.")
        return json.loads(data)


def fetch_catalog() -> dict:
    versions = fetch_json(f"{DDRAGON}/api/versions.json")
    if not isinstance(versions, list) or not versions:
        raise ValueError("Lista de versões do Data Dragon inválida.")
    version = versions[0]
    if not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("Versão do Data Dragon inválida.")
    data = fetch_json(f"{DDRAGON}/cdn/{version}/data/pt_BR/champion.json")
    return make_catalog(
        [{"id": row["key"], "name": row["name"], "image": row.get("image")}
         for row in data["data"].values()],
        version, "Riot Data Dragon",
    )


class AppState:
    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.portraits = PortraitCache(data_dir / "champion-icons")
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.logs = deque(maxlen=100)
        self.updater = UpdateManager(ROOT, self.log, data_dir=self.data_dir)
        self.connection = "waiting"
        self.phase: str | None = None
        self.detail = "Abra o cliente do League of Legends. A conexão é automática."
        self.catalog_revision = 1
        self.catalog_loading = False
        self.catalog_status = "Lista local disponível."
        self.settings_revision = 0
        self.catalog = read_catalog(ROOT / "champions.json")
        self.settings = Settings()

        try:
            cached = read_catalog(self.data_dir / "champions-cache.json")
            if len(cached["champions"]) >= len(self.catalog["champions"]):
                self.catalog = cached
                self.catalog_status = "Catálogo em cache disponível."
        except (OSError, ValueError, KeyError, TypeError):
            pass
        try:
            self.settings = Settings.from_dict(read_json(self.data_dir / "settings.json"))
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError):
            self.log("Preferências locais inválidas; automações iniciadas desligadas.")
        self.log(f"Gragas Assist iniciado. {len(self.catalog['champions'])} campeões disponíveis.")

    def log(self, message: str) -> None:
        with self.lock:
            stamp = time.strftime("%H:%M:%S")
            self.logs.append({"time": stamp, "message": message})
        print(f"[{stamp}] {message}", flush=True)

    def get_settings(self) -> Settings:
        with self.lock:
            return self.settings

    def save_settings(self, settings: Settings) -> int:
        with self.lock:
            write_json(self.data_dir / "settings.json", settings.to_dict())
            self.settings = settings
            self.settings_revision += 1
            revision = self.settings_revision
        self.log("Preferências salvas.")
        return revision

    def champion_name(self, champion_id: int) -> str:
        with self.lock:
            return next((row["name"] for row in self.catalog["champions"]
                         if row["id"] == champion_id), f"#{champion_id}")

    def champion_portrait(self, champion_id: int) -> bytes | None:
        with self.lock:
            champion = next((row for row in self.catalog["champions"]
                             if row["id"] == champion_id), None)
            version = self.catalog["version"]
        if champion is None:
            return None
        return self.portraits.get(champion_id, version, champion.get("image"))

    def set_connection(self, connected: bool, phase: str | None, detail: str) -> None:
        with self.lock:
            new_state = "connected" if connected else "waiting"
            changed = self.connection != new_state
            self.connection, self.phase, self.detail = new_state, phase, detail
        if changed:
            self.log("Conectado ao cliente do LoL." if connected else
                     "Conexão perdida; tentando reconectar.")

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "app": "gragas-assist",
                "connection": self.connection,
                "phase": self.phase,
                "detail": self.detail,
                "settings": self.settings.to_dict(),
                "settings_revision": self.settings_revision,
                "catalog": self.catalog,
                "catalog_revision": self.catalog_revision,
                "catalog_loading": self.catalog_loading,
                "catalog_status": self.catalog_status,
                "update": self.updater.snapshot(),
                "logs": list(self.logs),
            }

    def _install_catalog(self, catalog: dict) -> None:
        with self.lock:
            self.catalog = catalog
            self.catalog_revision += 1
            try:
                write_json(self.data_dir / "champions-cache.json", catalog)
            except OSError:
                self.log("Não foi possível salvar o catálogo; mantido em memória.")

    def refresh_catalog(self) -> bool:
        with self.lock:
            if self.catalog_loading or self.stop.is_set():
                return False
            self.catalog_loading = True
            self.catalog_status = "Consultando o Data Dragon…"
        threading.Thread(target=self._refresh_catalog, daemon=True).start()
        return True

    def _refresh_catalog(self) -> None:
        try:
            catalog = fetch_catalog()
            if self.stop.is_set():
                return
            with self.lock:
                if len(catalog["champions"]) < len(self.catalog["champions"]):
                    raise ValueError("Catálogo menor que a lista local.")
            self._install_catalog(catalog)
            with self.lock:
                self.catalog_status = "Catálogo atualizado pelo Data Dragon."
            self.log(f"Catálogo atualizado: {len(catalog['champions'])} campeões "
                     f"(Data Dragon {catalog['version']}).")
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            with self.lock:
                self.catalog_status = "Data Dragon indisponível; usando a lista local."
            self.log("Data Dragon indisponível; catálogo local preservado.")
        finally:
            with self.lock:
                self.catalog_loading = False

    def try_client_catalog(self, client: LcuClient) -> None:
        """Use the installed client's champion data if online refresh failed."""
        with self.lock:
            if self.catalog_loading or self.catalog_status == "Catálogo atualizado pelo Data Dragon.":
                return
        try:
            summary = client.get(CHAMPION_SUMMARY)
            if not isinstance(summary, list):
                return
            catalog = make_catalog([
                row for row in summary
                if isinstance(row, dict)
                and not str(row.get("alias", "")).startswith("Jade_")
                and type(row.get("id")) is int
                and 0 < row["id"] < 60000
            ], "cliente instalado", "LCU local")
            # Don't replace a newer complete catalog with an older client list.
            with self.lock:
                if (self.catalog_loading or self.catalog_status == "Catálogo atualizado pelo Data Dragon."
                        or len(catalog["champions"]) < len(self.catalog["champions"])):
                    return
                self._install_catalog(catalog)
                self.catalog_status = "Catálogo obtido do cliente instalado."
            self.log("Catálogo atualizado a partir do cliente do LoL.")
        except (LcuError, ValueError, TypeError, KeyError):
            pass


def run_automation(state: AppState) -> None:
    engine = AutomationEngine(
        state.get_settings, state.log, state.champion_name,
        running=lambda: not state.stop.is_set(),
    )
    client: LcuClient | None = None
    client_catalog_checked = False
    while not state.stop.is_set():
        try:
            if client is None:
                for candidate in discover_credentials():
                    if state.stop.is_set():
                        return
                    try:
                        possible = LcuClient(candidate)
                        phase = possible.get(GAMEFLOW)
                        if isinstance(phase, str) and phase:
                            client = possible
                            client_catalog_checked = False
                            engine.reset()
                            break
                    except (LcuError, OSError, ValueError):
                        continue
                if client is None:
                    state.set_connection(False, None,
                                         "Aguardando o cliente do League of Legends…")
                    state.stop.wait(2.5)
                    continue
            else:
                phase = client.get(GAMEFLOW)
            if not isinstance(phase, str) or not phase:
                raise LcuError("Gameflow não disponível.")
            state.set_connection(True, phase, "Cliente conectado via LCU.")
            engine.tick(client, phase)
            # Don't delay a ready check or an active selection with a catalog request.
            if not client_catalog_checked and phase in ("None", "Lobby", "Matchmaking"):
                with state.lock:
                    loading = state.catalog_loading
                if not loading:
                    client_catalog_checked = True
                    state.try_client_catalog(client)
        except (LcuError, OSError) as error:
            if client:
                state.log(f"LCU: {error}")
            client = None
            engine.reset()
            state.set_connection(False, None, "Cliente desconectado; reconectando…")
            state.stop.wait(1.5)
        state.stop.wait(0.5)


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"

    def __init__(self, port: int, state: AppState):
        self.state = state
        self.control_token = secrets.token_urlsafe(32)
        self.page = (ROOT / "index.html").read_text(encoding="utf-8").replace(
            "__CONTROL_TOKEN__", self.control_token,
        ).encode("utf-8")
        super().__init__(("127.0.0.1", port), Handler)

    def server_bind(self):
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class Handler(BaseHTTPRequestHandler):
    server: LocalServer

    def log_message(self, *args):
        # Logs show application events, not repetitive polling requests.
        pass

    def _reply(self, status: int, data: bytes = b"", content_type="application/json; charset=utf-8",
               cache_control="no-store"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                         "style-src 'self' 'unsafe-inline'; connect-src 'self'; "
                         "object-src 'none'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (ConnectionAbortedError, BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, status: int, data: dict):
        self._reply(status, json.dumps(data, ensure_ascii=False).encode("utf-8"))

    def _valid_host(self) -> bool:
        return self.headers.get("Host") in (
            f"127.0.0.1:{self.server.server_port}",
            f"localhost:{self.server.server_port}",
        )

    def do_GET(self):
        if not self._valid_host():
            return self._json(403, {"error": "Host não autorizado."})
        path = self.path.split("?", 1)[0]
        if path == "/":
            return self._reply(200, self.server.page, "text/html; charset=utf-8")
        if path == "/api/state":
            return self._json(200, self.server.state.snapshot())
        icon = re.fullmatch(r"/api/champion-icon/([1-9]\d{0,5})\.png", path)
        if icon:
            data = self.server.state.champion_portrait(int(icon.group(1)))
            if data is not None:
                return self._reply(200, data, "image/png", "private, max-age=3600")
            return self._json(404, {"error": "Retrato indisponível."})
        if path == "/favicon.ico":
            return self._reply(204)
        return self._json(404, {"error": "Página não encontrada."})

    def do_POST(self):
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin")
        token = self.headers.get("X-Gragas-Token", "")
        if (not self._valid_host()
                or (origin is not None and origin != f"http://{host}")
                or not token.isascii()
                or not secrets.compare_digest(token, self.server.control_token)):
            return self._json(403, {"error": "Requisição não autorizada."})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 16384 or self.headers.get_content_type() != "application/json":
                raise ValueError("Corpo JSON inválido.")
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError("Objeto JSON esperado.")
        except (ValueError, UnicodeError):
            return self._json(400, {"error": "Corpo JSON inválido."})

        state = self.server.state
        try:
            if self.path == "/api/settings":
                settings = Settings.from_dict(body)
                revision = state.save_settings(settings)
                return self._json(200, {"settings": settings.to_dict(), "settings_revision": revision})
            if self.path == "/api/refresh-champions":
                started = state.refresh_catalog()
                return self._json(202, {"started": started})
            if self.path == "/api/check-update":
                with state.lock:
                    started = not state.stop.is_set() and state.updater.check()
                return self._json(202, {"started": started, "update": state.updater.snapshot()})
            if self.path == "/api/install-update":
                version = body.get("version")
                if not isinstance(version, str):
                    return self._json(400, {"error": "Versão de atualização inválida."})
                with state.lock:
                    started = not state.stop.is_set() and state.updater.install(version)
                if not started:
                    return self._json(409, {"error": "Atualização indisponível ou já em andamento."})
                return self._json(202, {"started": True, "update": state.updater.snapshot()})
            if self.path == "/api/shutdown":
                with state.lock:
                    if state.updater.is_installing():
                        return self._json(409, {"error": "Aguarde o término da atualização."})
                    state.stop.set()
                self._json(200, {"stopped": True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            return self._json(404, {"error": "Endpoint não encontrado."})
        except ValueError as error:
            return self._json(400, {"error": str(error)})
        except OSError:
            return self._json(500, {"error": "Não foi possível salvar as preferências."})


def main() -> int:
    parser = argparse.ArgumentParser(description="Gragas Assist")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("Porta inválida.")
    state = AppState(args.data_dir)
    try:
        server = LocalServer(args.port, state)
    except OSError:
        print(f"Não foi possível abrir a porta {args.port}. "
              "Verifique se o Gragas Assist já está em execução.", flush=True)
        return 1
    url = f"http://127.0.0.1:{server.server_port}"
    print(f"\nInterface: {url}\nCtrl+C para encerrar.\n", flush=True)
    worker = threading.Thread(target=run_automation, args=(state,), daemon=True)
    worker.start()
    state.refresh_catalog()
    state.updater.check()
    if not args.no_browser:
        threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        state.stop.set()
        server.server_close()
        worker.join(timeout=3)
        print("Gragas Assist encerrado.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
