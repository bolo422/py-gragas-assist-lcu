"""Connection discovery and HTTP transport for the local League client."""

from __future__ import annotations

import base64
import http.client
import json
import os
import re
import ssl
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


GAMEFLOW = "/lol-gameflow/v1/gameflow-phase"
READY_CHECK = "/lol-matchmaking/v1/ready-check"
CHAMP_SELECT = "/lol-champ-select/v1/session"
PICKABLE = "/lol-champ-select/v1/pickable-champion-ids"
BANNABLE = "/lol-champ-select/v1/bannable-champion-ids"
DISABLED = "/lol-champ-select/v1/disabled-champion-ids"
GRID_CHAMPIONS = "/lol-champ-select/v1/grid-champions"
CHAMPION_SUMMARY = "/lol-game-data/assets/v1/champion-summary.json"


@dataclass(frozen=True)
class Credentials:
    port: int
    token: str = field(repr=False)


class LcuError(Exception):
    pass


class LcuConnectionError(LcuError):
    pass


class LcuHttpError(LcuError):
    def __init__(self, status: int, method: str, path: str):
        self.status = status
        super().__init__(f"HTTP {status}: {method} {path}")


def _credentials(port: Any, token: Any) -> Credentials | None:
    try:
        port = int(port)
    except (TypeError, ValueError):
        return None
    if 1 <= port <= 65535 and isinstance(token, str) and token.strip():
        return Credentials(port, token.strip())
    return None


def parse_command_line(command: str) -> Credentials | None:
    """Use ONLY the League pair, never the Riot launcher credentials."""

    def argument(name: str) -> str | None:
        match = re.search(
            r'(?:^|[\s"])--' + re.escape(name) + r'=(?:"([^"]+)"|([^\s"]+))',
            command,
        )
        return (match.group(1) or match.group(2)) if match else None

    return _credentials(argument("app-port"), argument("remoting-auth-token"))


def parse_lockfile(content: str) -> Credentials | None:
    fields = content.strip().split(":")
    if len(fields) != 5:
        return None
    name, pid, port, token, protocol = fields
    if name.lower() not in {"leagueclient", "leagueclient.exe"}:
        return None
    if not pid.isdigit() or int(pid) <= 0 or protocol.lower() != "https":
        return None
    return _credentials(port, token)


def _league_processes() -> list[dict]:
    if os.name != "nt":
        return []
    command = (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        "Get-CimInstance Win32_Process -Filter "
        "\"Name='LeagueClient.exe' OR Name='LeagueClientUx.exe'\" | "
        "Select-Object Name,ExecutablePath,CommandLine | ConvertTo-Json -Compress"
    )
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True,
            encoding="utf-8-sig",
            errors="replace",
            timeout=6,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
        if result.returncode or not result.stdout.strip():
            return []
        records = json.loads(result.stdout)
        records = records if isinstance(records, list) else [records]
        return [row for row in records if isinstance(row, dict)]
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return []


def discover_credentials() -> list[Credentials]:
    """Return candidate pairs; callers probe the gameflow endpoint before use."""
    candidates: list[Credentials] = []
    paths: list[Path] = []

    def add(candidate: Credentials | None) -> None:
        if candidate and candidate not in candidates:
            candidates.append(candidate)

    add(_credentials(os.environ.get("LCU_PORT"), os.environ.get("LCU_TOKEN")))
    for process in _league_processes():
        executable = process.get("ExecutablePath")
        if isinstance(executable, str) and executable:
            install = Path(executable).parent
            paths.extend((install / "lockfile", install / "Runtime" / "lockfile"))
        command = process.get("CommandLine")
        if isinstance(command, str):
            add(parse_command_line(command))

    # Default folder and common custom installations.
    root = Path(os.environ.get("SystemDrive", "C:") + "\\")
    roots = [root]
    for env in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        if os.environ.get(env):
            roots.append(Path(os.environ[env]))
    for directory in roots:
        install = directory / "Riot Games" / "League of Legends"
        paths.extend((install / "lockfile", install / "Runtime" / "lockfile"))

    for path in dict.fromkeys(paths):
        try:
            add(parse_lockfile(path.read_text(encoding="utf-8-sig")))
        except (OSError, UnicodeError):
            pass
    return candidates


class LcuClient:
    """Local-only API client. No proxy, no redirects, no token logging."""

    def __init__(self, credentials: Credentials, timeout: float = 2.0):
        self.credentials = credentials
        self.timeout = timeout
        auth = f"riot:{credentials.token}".encode("utf-8")
        self._auth = "Basic " + base64.b64encode(auth).decode("ascii")
        ca_file = os.environ.get("LCU_CA_FILE")
        if ca_file:
            self._tls = ssl.create_default_context(cafile=ca_file)
            # Riot's local certificate need not be issued to 127.0.0.1.
            self._tls.check_hostname = False
        else:
            # The client uses its own certificate. This exception is scoped
            # to this connection to 127.0.0.1, not global HTTPS requests.
            self._tls = ssl._create_unverified_context()

    def request(self, method: str, path: str, body: dict | None = None) -> Any:
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError("Endpoint LCU inválido.")
        connection = http.client.HTTPSConnection(
            "127.0.0.1", self.credentials.port, timeout=self.timeout, context=self._tls
        )
        headers = {
            "Authorization": self._auth,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        try:
            connection.request(method, path, body=payload, headers=headers)
            response = connection.getresponse()
            raw = response.read()
            if not 200 <= response.status < 300:
                raise LcuHttpError(response.status, method, path)
            if raw:
                try:
                    return json.loads(raw)
                except (ValueError, UnicodeError) as error:
                    raise LcuError(f"Resposta JSON inválida: {method} {path}") from error
            return None
        except (OSError, http.client.HTTPException) as error:
            raise LcuConnectionError(
                f"O cliente local não respondeu: {type(error).__name__}."
            ) from error
        finally:
            connection.close()

    def get(self, path: str) -> Any:
        return self.request("GET", path)
