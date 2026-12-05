"""Check the official GitHub release and safely replace the application files."""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import re
import shutil
import stat
import tempfile
import threading
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit


# Change this in each release, together with its tag and ZIP name.
APP_VERSION = "1.1.0"
REPOSITORY = "bolo422/py-gragas-assist-lcu"
LATEST_RELEASE_URL = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"

# The flat distribution ZIP must include these files. User preferences, caches,
# the Git repository, and unrelated local files never participate in an update.
# Replace the updater itself last, so the on-disk version is changed only after
# all other application files have been written successfully.
PACKAGE_FILES = (
    "automation.py", "lcu.py", "portraits.py", "champions.json", "index.html",
    "README.md", "LICENSE.txt", "app.py", "start.bat", "updater.py",
)
MAX_RELEASE_BYTES = 1024 * 1024
MAX_ZIP_BYTES = 16 * 1024 * 1024
MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_UNPACKED_BYTES = 32 * 1024 * 1024
MAX_EXTRA_MODULES = 32
EXTRA_MODULE_PATTERN = re.compile(r"gragas_[a-z][a-z0-9_]{0,63}\.py")
INSTALL_LOCK_NAME = ".gragas-update-lock"
INSTALLED_RELEASE_FILE = "installed-release.json"
RELEASE_CDN = frozenset({
    "release-assets.githubusercontent.com",
    "objects.githubusercontent.com",
    "github-releases.githubusercontent.com",
})
VERSION_PATTERN = re.compile(r"v?(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")


class UpdateError(Exception):
    """A user-facing update failure that leaves the installation unchanged."""


class RecoveryRequired(UpdateError):
    """An unusual filesystem failure prevented a complete rollback."""


class InstalledVersionChanged(UpdateError):
    """Another running instance has already installed an equal or newer release."""


@dataclass(frozen=True)
class ReleaseAsset:
    version: str
    tag: str
    url: str
    size: int
    sha256: str


def version_tuple(value: str) -> tuple[int, int, int]:
    match = VERSION_PATTERN.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise UpdateError("Versão inválida: era esperada uma versão estável X.Y.Z.")
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


def newer_than(candidate: str, current: str = APP_VERSION) -> bool:
    return version_tuple(candidate) > version_tuple(current)


def asset_url(tag: str, version: str) -> str:
    return f"https://github.com/{REPOSITORY}/releases/download/{tag}/GragasAssist-v{version}.zip"


def parse_release(data: object, current: str = APP_VERSION) -> tuple[str | None, ReleaseAsset | None]:
    """Interpret GitHub's latest stable release without trusting arbitrary URLs."""
    if not isinstance(data, dict):
        raise UpdateError("Resposta de release inválida.")
    if data.get("draft") is not False or data.get("prerelease") is not False:
        raise UpdateError("A release recebida não é uma versão estável publicada.")
    tag = data.get("tag_name")
    version = ".".join(map(str, version_tuple(tag)))
    if not newer_than(version, current):
        return version, None
    name = f"GragasAssist-v{version}.zip"
    assets = data.get("assets")
    if not isinstance(assets, list):
        raise UpdateError("A nova versão não contém o pacote de instalação.")
    matches = [item for item in assets if isinstance(item, dict) and item.get("name") == name]
    if len(matches) != 1:
        raise UpdateError("A nova versão não contém um pacote ZIP de instalação único.")
    asset = matches[0]
    url = asset_url(tag, version)
    if asset.get("state") != "uploaded" or asset.get("browser_download_url") != url:
        raise UpdateError("Origem do pacote de instalação inválida.")
    size = asset.get("size")
    if type(size) is not int or not 0 < size <= MAX_ZIP_BYTES:
        raise UpdateError("Tamanho do pacote de instalação inválido.")
    digest = asset.get("digest")
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[a-fA-F0-9]{64}", digest):
        raise UpdateError("A nova versão não possui um SHA-256 verificável no GitHub.")
    return version, ReleaseAsset(version, tag, url, size, digest[7:].lower())


def trusted_url(url: str, initial_url: str, *, download: bool) -> bool:
    if url == initial_url:
        return True
    if not download:
        return False
    try:
        parsed = urlsplit(url)
        return (parsed.scheme == "https" and parsed.hostname in RELEASE_CDN
                and parsed.username is None and parsed.password is None
                and parsed.port in (None, 443) and not parsed.fragment)
    except ValueError:
        return False


class TrustedRedirects(urllib.request.HTTPRedirectHandler):
    def __init__(self, initial_url: str, *, download: bool):
        super().__init__()
        self.initial_url = initial_url
        self.download = download

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not trusted_url(newurl, self.initial_url, download=self.download):
            raise UpdateError("Redirecionamento de download não autorizado.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def get_bytes(url: str, limit: int, *, download: bool = False) -> bytes:
    # urllib's default HTTPS handler validates certificates. In particular, do
    # not reuse any SSL settings used for Riot's loopback-only LCU connection.
    headers = {
        "User-Agent": f"GragasAssist/{APP_VERSION}",
        "Accept": "application/octet-stream" if download else "application/vnd.github+json",
    }
    if not download:
        headers["X-GitHub-Api-Version"] = "2022-11-28"
    opener = urllib.request.build_opener(TrustedRedirects(url, download=download))
    request = urllib.request.Request(url, headers=headers)
    with opener.open(request, timeout=15 if download else 8) as response:
        if not trusted_url(response.geturl(), url, download=download):
            raise UpdateError("Origem da resposta não autorizada.")
        result = response.read(limit + 1)
    if len(result) > limit:
        raise UpdateError("A resposta do GitHub excedeu o tamanho permitido.")
    return result


def check_release(current: str = APP_VERSION) -> tuple[str | None, ReleaseAsset | None]:
    try:
        raw = get_bytes(LATEST_RELEASE_URL, MAX_RELEASE_BYTES)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None, None  # No published stable release.
        raise
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError) as error:
        raise UpdateError("Resposta de release inválida.") from error
    return parse_release(data, current)


def download_release(release: ReleaseAsset) -> bytes:
    # This also validates direct use of this function independently of parsing.
    if (release.version != ".".join(map(str, version_tuple(release.tag)))
            or release.url != asset_url(release.tag, release.version)
            or type(release.size) is not int or not 0 < release.size <= MAX_ZIP_BYTES
            or not re.fullmatch(r"[a-f0-9]{64}", release.sha256)):
        raise UpdateError("Metadados do pacote de instalação inválidos.")
    data = get_bytes(release.url, release.size, download=True)
    if len(data) != release.size:
        raise UpdateError("O tamanho do download não corresponde à release.")
    if not hmac.compare_digest(hashlib.sha256(data).hexdigest(), release.sha256):
        raise UpdateError("SHA-256 do download não corresponde à release.")
    return data


def load_installed_release(data_dir: Path, current: str) -> dict | None:
    """A manual installation has no verified ZIP hash; do not infer one."""
    try:
        with (data_dir / INSTALLED_RELEASE_FILE).open("rb") as source:
            raw = source.read(4097)
        if len(raw) > 4096:
            return None
        record = json.loads(raw)
        if (not isinstance(record, dict) or record.get("version") != current
                or version_tuple(record.get("tag")) != version_tuple(current)
                or not isinstance(record.get("sha256"), str)
                or not re.fullmatch(r"[a-f0-9]{64}", record["sha256"])):
            return None
        return {key: record[key] for key in ("version", "tag", "sha256")}
    except (OSError, ValueError, TypeError, UpdateError):
        return None


def save_installed_release(data_dir: Path, release: ReleaseAsset) -> None:
    """Save the verified ZIP digest only after its installation succeeds."""
    data_dir.mkdir(parents=True, exist_ok=True)
    record = {"version": release.version, "tag": release.tag, "sha256": release.sha256}
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=data_dir,
                                         prefix=".installed-release-", suffix=".tmp", delete=False) as target:
            temporary = Path(target.name)
            json.dump(record, target, indent=2)
            target.write("\n")
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary, data_dir / INSTALLED_RELEASE_FILE)
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def is_regular_file(info: os.stat_result) -> bool:
    return (stat.S_ISREG(info.st_mode)
            and not (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))


def source_version(path: Path) -> str:
    """Read the static version without importing or executing the source."""
    with path.open("rb") as source:
        raw = source.read(MAX_FILE_BYTES + 1)
    if not 0 < len(raw) <= MAX_FILE_BYTES:
        raise UpdateError("Arquivo de versão inválido.")
    text = raw.decode("utf-8-sig")
    matches = re.findall(r'^APP_VERSION[ \t]*=[ \t]*([\'"])([^\'"\r\n]+)\1[ \t\r]*$',
                         text, re.MULTILINE)
    if len(matches) != 1:
        raise UpdateError("Versão estática não encontrada no atualizador.")
    value = matches[0][1]
    if value != ".".join(map(str, version_tuple(value))):
        raise UpdateError("Versão estática inválida no atualizador.")
    return value


def extract_package(data: bytes, destination: Path, version: str) -> tuple[str, ...]:
    """Extract approved runtime files; never follow paths from the archive."""
    if not 0 < len(data) <= MAX_ZIP_BYTES:
        raise UpdateError("Tamanho do pacote ZIP inválido.")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members: dict[str, zipfile.ZipInfo] = {}
            total = 0
            for member in archive.infolist():
                name = member.filename
                mode = stat.S_IFMT(member.external_attr >> 16)
                if ((name not in PACKAGE_FILES and not EXTRA_MODULE_PATTERN.fullmatch(name))
                        or name in members or member.orig_filename != name
                        or member.is_dir() or mode not in (0, stat.S_IFREG)
                        or member.external_attr & (stat.FILE_ATTRIBUTE_REPARSE_POINT | 0x10)
                        or member.flag_bits & 1 or len(members) >= len(PACKAGE_FILES) + MAX_EXTRA_MODULES):
                    raise UpdateError("O ZIP contém arquivos ou caminhos não permitidos.")
                total += member.file_size
                if not 0 < member.file_size <= MAX_FILE_BYTES or total > MAX_UNPACKED_BYTES:
                    raise UpdateError("O conteúdo descompactado excede os limites permitidos.")
                members[name] = member
            if not set(PACKAGE_FILES) <= set(members):
                raise UpdateError("O pacote não contém todos os arquivos necessários.")
            # The updater may introduce new, namespaced Python modules; they are
            # allowed only when the destination does not already exist. Future
            # releases must add introduced modules to PACKAGE_FILES so later
            # versions may replace them. Keep updater.py as the last file.
            new_modules = tuple(sorted(set(members) - set(PACKAGE_FILES)))
            ordered = PACKAGE_FILES[:-1] + new_modules + (PACKAGE_FILES[-1],)
            for name in ordered:
                member = members[name]
                # Bounded reads also validate the real extracted length and CRC.
                with archive.open(member) as source:
                    content = source.read(member.file_size + 1)
                if len(content) != member.file_size:
                    raise UpdateError("Tamanho descompactado incompatível com o ZIP.")
                with (destination / name).open("xb") as target:
                    target.write(content)
        # Guard against an accidentally mislabeled release. Never import or
        # execute the downloaded Python files during installation.
        if source_version(destination / "updater.py") != version:
            raise UpdateError("A versão interna do pacote não corresponde à release.")
        return ordered
    except UpdateError:
        raise
    except Exception as error:
        raise UpdateError("Pacote ZIP inválido ou impossível de descompactar.") from error


def install_package(root: Path, data: bytes, version: str) -> None:
    """Stage, validate, and replace approved files with rollback on failure."""
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise UpdateError("Pasta do aplicativo inválida.")
    # An atomic directory creation protects the same installation even when
    # separate app processes have been launched using different HTTP ports.
    install_lock = root / INSTALL_LOCK_NAME
    try:
        install_lock.mkdir()
    except FileExistsError as error:
        raise UpdateError("Outra instalação está em andamento ou foi interrompida. "
                          "Aguarde ou consulte o README para recuperar os arquivos.") from error
    keep_lock = False
    try:
        _install_locked(root, data, version)
    except RecoveryRequired:
        keep_lock = True
        raise
    finally:
        if not keep_lock:
            try:
                install_lock.rmdir()
            except OSError:
                pass


def _install_locked(root: Path, data: bytes, version: str) -> None:
    stage = Path(tempfile.mkdtemp(prefix=".gragas-update-", dir=root))
    # Verify the exact directory before potentially removing it recursively.
    if stage.resolve().parent != root or not stage.name.startswith(".gragas-update-"):
        raise UpdateError("Pasta temporária de atualização inválida.")
    keep_backups = False
    replaced: list[str] = []
    originals: set[str] = set()
    unpacked, backup = stage / "files", stage / "backup"
    try:
        unpacked.mkdir()
        backup.mkdir()
        ordered = extract_package(data, unpacked, version)
        # Validate and back up the entire existing installation before changing
        # anything. Reject symlink/reparse-point targets instead of following them.
        for name in ordered:
            target = root / name
            try:
                info = target.lstat()
            except FileNotFoundError:
                continue
            if name not in PACKAGE_FILES:
                raise UpdateError(f"O pacote contém um novo módulo que conflita com um arquivo local: {name}.")
            if not is_regular_file(info):
                raise UpdateError(f"Arquivo de destino não regular: {name}.")
            if name == "updater.py":
                installed_version = source_version(target)
                if not newer_than(version, installed_version) or newer_than(installed_version, APP_VERSION):
                    raise InstalledVersionChanged(f"A pasta já contém a versão v{installed_version}. "
                                                  "Encerre o aplicativo e abra start.bat novamente.")
            shutil.copy2(target, backup / name)
            originals.add(name)
        for name in ordered:
            os.replace(unpacked / name, root / name)
            replaced.append(name)
    except Exception as error:
        rollback_failed = False
        for name in reversed(replaced):
            try:
                if name in originals:
                    os.replace(backup / name, root / name)
                else:
                    (root / name).unlink()
            except OSError:
                rollback_failed = True
        if rollback_failed:
            keep_backups = True
            raise RecoveryRequired(
                f"Falha ao restaurar todos os arquivos. Backups preservados em {stage.name}; "
                "não reinicie antes de restaurar a instalação."
            ) from error
        if isinstance(error, UpdateError):
            raise
        raise UpdateError("Não foi possível aplicar a atualização; arquivos anteriores preservados.") from error
    finally:
        if not keep_backups and stage.resolve().parent == root:
            # Cleanup failure does not invalidate a completed update or rollback.
            shutil.rmtree(stage, ignore_errors=True)


class UpdateManager:
    """A single background update worker, independent of game automation."""

    def __init__(self, root: Path, log, current: str = APP_VERSION, *, data_dir: Path | None = None):
        version_tuple(current)
        self.root = root
        self.current = current
        self.data_dir = data_dir if data_dir is not None else root / "data"
        self.installed_release = load_installed_release(self.data_dir, current)
        self.log = log
        self.lock = threading.Lock()
        self.status = "idle"
        self.detail = "Aguardando verificação de atualizações."
        self.latest: str | None = None
        self.release: ReleaseAsset | None = None
        self.worker: threading.Thread | None = None

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "current_version": self.current,
                "installed_release": self.installed_release,
                "latest_version": self.latest,
                "status": self.status,
                "detail": self.detail,
                "available": self.release is not None and self.status in ("available", "error"),
                "busy": self.status in ("checking", "downloading", "installing"),
                "installing": self.status in ("downloading", "installing"),
                "restart_required": self.status == "restart_required",
            }

    def is_installing(self) -> bool:
        with self.lock:
            return self.status in ("downloading", "installing")

    def check(self) -> bool:
        with self.lock:
            if self.status in ("checking", "downloading", "installing", "restart_required", "recovery_required"):
                return False
            if self.worker is not None and self.worker.is_alive():
                return False
            self.release, self.latest = None, None
            self.status, self.detail = "checking", "Consultando as releases do GitHub."
            self.worker = threading.Thread(target=self._check, name="release-check", daemon=True)
            try:
                self.worker.start()
            except RuntimeError:
                self.status, self.detail = "error", "Não foi possível iniciar a verificação."
                return False
            return True

    def _check(self) -> None:
        try:
            latest, release = check_release(self.current)
            if release is not None:
                status, detail = "available", f"Nova versão disponível: v{release.version}."
            elif latest is None:
                status, detail = "current", "Nenhuma release estável disponível no GitHub."
            else:
                status, detail = "current", "Nenhuma versão mais nova disponível."
            with self.lock:
                self.latest, self.release = latest, release
                self.status, self.detail = status, detail
        except UpdateError as error:
            with self.lock:
                self.status, self.detail = "error", str(error)
        except Exception:
            with self.lock:
                self.status, self.detail = "error", "GitHub indisponível; tente verificar novamente."

    def install(self, version: str) -> bool:
        with self.lock:
            release = self.release
            if (release is None or self.status not in ("available", "error")
                    or release.version != version or not newer_than(release.version, self.current)
                    or (self.worker is not None and self.worker.is_alive())):
                return False
            self.status, self.detail = "downloading", f"Baixando a versão v{release.version}."
            # Non-daemon: even if the terminal receives a normal Ctrl+C, Python
            # waits for the installation or rollback to finish before exiting.
            self.worker = threading.Thread(target=self._install, args=(release,),
                                           name="release-install", daemon=False)
            try:
                self.worker.start()
            except RuntimeError:
                self.status, self.detail = "error", "Não foi possível iniciar a instalação."
                return False
            return True

    def _install(self, release: ReleaseAsset) -> None:
        metadata_warning = False
        try:
            data = download_release(release)
            with self.lock:
                self.status, self.detail = "installing", "Validando e instalando os arquivos. Não encerre o aplicativo."
            install_package(self.root, data, release.version)
            status = "restart_required"
            detail = f"v{release.version} instalada. Encerre o aplicativo e abra start.bat novamente."
            try:
                save_installed_release(self.data_dir, release)
            except Exception:
                # The application files were already replaced correctly. A
                # metadata write failure must not misreport or undo the update.
                metadata_warning = True
        except RecoveryRequired as error:
            status, detail = "recovery_required", str(error)
        except InstalledVersionChanged as error:
            status, detail = "restart_required", str(error)
        except UpdateError as error:
            status, detail = "error", str(error)
        except Exception:
            status, detail = "error", "Não foi possível concluir a atualização. Tente novamente."
        with self.lock:
            self.status, self.detail = status, detail
        # AppState.snapshot takes its own lock before this lock. Never call the
        # logger under the updater lock (it also takes AppState's lock).
        if metadata_warning:
            self.log("Atualização instalada, mas não foi possível salvar o SHA-256 local.")
        self.log(f"Atualização: {detail}")
