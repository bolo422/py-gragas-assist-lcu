"""Download and cache the square champion portraits used by the preference UI."""

from __future__ import annotations

import os
import re
import threading
import urllib.request
from pathlib import Path


DDRAGON = "https://ddragon.leagueoflegends.com"
CDRAGON_ICONS = (
    "https://raw.communitydragon.org/latest/plugins/"
    "rcp-be-lol-game-data/global/default/v1/champion-icons"
)
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
MAX_ICON_BYTES = 1024 * 1024


def valid_icon_name(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]+\.png", value) is not None


def valid_version(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"\d+\.\d+\.\d+", value) is not None


def valid_png(data: bytes) -> bool:
    return (PNG_SIGNATURE == data[:8] and len(data) > len(PNG_SIGNATURE)
            and len(data) <= MAX_ICON_BYTES)


def download_png(url: str) -> bytes:
    request = urllib.request.Request(
        url, headers={"User-Agent": "GragasAssist/1.0", "Accept": "image/png"},
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        data = response.read(MAX_ICON_BYTES + 1)
    if not valid_png(data):
        raise ValueError("Retrato inválido.")
    return data


class PortraitCache:
    def __init__(self, directory: Path):
        self.directory = directory
        self._guard = threading.Lock()
        self._locks: dict[int, threading.Lock] = {}

    @staticmethod
    def _read(path: Path) -> bytes | None:
        try:
            with path.open("rb") as stream:
                data = stream.read(MAX_ICON_BYTES + 1)
            return data if valid_png(data) else None
        except OSError:
            return None

    def get(self, champion_id: int, version: str, filename: str | None = None) -> bytes | None:
        if type(champion_id) is not int or not 0 < champion_id <= 999999:
            return None
        version_key = version if valid_version(version) else "latest"
        path = self.directory / version_key / f"{champion_id}.png"
        with self._guard:
            lock = self._locks.setdefault(champion_id, threading.Lock())
        with lock:
            cached = self._read(path)
            if cached is not None:
                return cached
            urls = []
            if valid_version(version) and valid_icon_name(filename):
                urls.append(f"{DDRAGON}/cdn/{version}/img/champion/{filename}")
            # Numeric IDs also work when the offline catalog has no filenames.
            urls.append(f"{CDRAGON_ICONS}/{champion_id}.png")
            for url in urls:
                try:
                    data = download_png(url)
                    if not valid_png(data):
                        continue
                except (OSError, ValueError):
                    continue
                try:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    temporary = path.with_suffix(".tmp")
                    temporary.write_bytes(data)
                    os.replace(temporary, path)
                except OSError:
                    # A failed cache write should not prevent displaying the icon.
                    pass
                return data

            # Keep a previously downloaded portrait usable even if a new patch
            # cannot be fetched while offline.
            try:
                older = sorted(self.directory.glob(f"*/{champion_id}.png"),
                               key=lambda item: item.stat().st_mtime, reverse=True)
                for item in older:
                    data = self._read(item)
                    if data is not None:
                        return data
            except OSError:
                pass
        return None
