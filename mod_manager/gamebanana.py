"""GameBanana API v11 client, URL parser, and archive downloader."""

from __future__ import annotations

from dataclasses import dataclass
import gzip
import json
import os
from pathlib import Path
import re
import ssl
from typing import Callable
import urllib.error
import urllib.parse
import urllib.request

from .models import ModEntry

USER_AGENT = "mod-manager/0.1 (Linux TUI)"
_MOD_URL_RE = re.compile(r"^/mods/(?:download/)?(\d+)(?:/.*)?$")
_CA_BUNDLE_CANDIDATES = (
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/ssl/certs/ca-bundle.crt",
    "/etc/pki/tls/certs/ca-bundle.crt",
    "/etc/ssl/cert.pem",
)


def _build_ssl_context() -> ssl.SSLContext:
    """Create an SSLContext that falls back to NixOS/Linux CA bundles if cafile is unset."""
    ctx = ssl.create_default_context()
    if os.environ.get("SSL_CERT_FILE") or ssl.get_default_verify_paths().cafile:
        return ctx
    for candidate in _CA_BUNDLE_CANDIDATES:
        if Path(candidate).is_file():
            ctx.load_verify_locations(cafile=candidate)
            return ctx
    return ctx


class GameBananaError(RuntimeError):
    """Raised on invalid GameBanana URLs, network failures, or API errors."""


class GameBananaUnavailableError(GameBananaError):
    """Raised when a GameBanana mod or file is no longer available on the server."""


@dataclass
class GBFile:
    """Single downloadable file attached to a GameBanana mod."""

    file_id: int
    filename: str
    size_bytes: int
    download_url: str
    date_added: int
    archived: bool
    description: str = ""
    md5: str = ""


@dataclass
class GBModInfo:
    """Metadata fetched from GameBanana's Mod ProfilePage endpoint."""

    mod_id: int
    name: str
    author: str
    profile_url: str
    date_added: int
    date_modified: int
    date_updated: int
    files: list[GBFile]


@dataclass
class UpdateCheckResult:
    """Result of checking a tracked ModEntry against GameBanana."""

    mod_id: str
    info: GBModInfo | None
    has_update: bool
    reason: str
    newer_files: list[GBFile]
    error: str = ""


def parse_gamebanana_url(raw_url: str) -> int:
    """Extract numeric GameBanana mod ID from a mod URL."""
    cleaned = raw_url.strip()
    if not cleaned:
        raise GameBananaError("URL cannot be empty.")
    if "://" not in cleaned:
        cleaned = f"https://{cleaned}"
    parsed = urllib.parse.urlparse(cleaned)
    host = parsed.netloc.lower()
    if host not in ("gamebanana.com", "www.gamebanana.com"):
        raise GameBananaError("URL must be a gamebanana.com mod link.")
    match = _MOD_URL_RE.match(parsed.path)
    if not match:
        raise GameBananaError(
            "Expected a GameBanana mod URL like https://gamebanana.com/mods/123456."
        )
    return int(match.group(1))


def sanitize_folder_name(name: str, fallback: str = "unnamed") -> str:
    """Sanitize a mod or author name into a safe single directory component."""
    cleaned = re.sub(r'[\\/:*?"<>|\x00]+', "_", name).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    cleaned = cleaned.lstrip(".")
    if not cleaned or cleaned in (".", ".."):
        return fallback
    return cleaned


def _fetch_json(url: str, timeout: float = 15.0) -> dict:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_build_ssl_context()) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                raw = gzip.decompress(raw)
    except urllib.error.HTTPError as exc:
        if exc.code in (404, 410):
            raise GameBananaUnavailableError(
                f"GameBanana HTTP {exc.code}: {exc.reason}"
            ) from exc
        raise GameBananaError(f"GameBanana HTTP {exc.code}: {exc.reason}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise GameBananaError(f"Network error contacting GameBanana: {exc}") from exc

    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GameBananaError(f"Invalid JSON from GameBanana: {exc}") from exc
    if not isinstance(data, dict):
        raise GameBananaError("Unexpected response format from GameBanana.")
    return data


def parse_mod_profile_payload(data: dict, mod_id: int) -> GBModInfo:
    """Convert raw ProfilePage JSON payload into GBModInfo."""
    if data.get("_bIsTrashed"):
        raise GameBananaUnavailableError(f"GameBanana mod {mod_id} has been trashed.")
    if data.get("_bIsPrivate") or data.get("_bIsWithheld"):
        raise GameBananaUnavailableError(
            f"GameBanana mod {mod_id} is private or withheld."
        )

    name = str(data.get("_sName") or f"mod_{mod_id}").strip()
    submitter = data.get("_aSubmitter") or {}
    author = str(submitter.get("_sName") or "unknown_author").strip()
    profile_url = str(data.get("_sProfileUrl") or f"https://gamebanana.com/mods/{mod_id}")

    files: list[GBFile] = []
    for item in data.get("_aFiles") or []:
        if not isinstance(item, dict):
            continue
        dl_url = str(item.get("_sDownloadUrl") or "").strip()
        fname = str(item.get("_sFile") or "").strip()
        if not dl_url or not fname:
            continue
        files.append(
            GBFile(
                file_id=int(item.get("_idRow", 0)),
                filename=fname,
                size_bytes=int(item.get("_nFilesize", 0)),
                download_url=dl_url,
                date_added=int(item.get("_tsDateAdded", 0)),
                archived=bool(item.get("_bIsArchived", False)),
                description=str(item.get("_sDescription") or "").strip(),
                md5=str(item.get("_sMd5Checksum") or "").strip(),
            )
        )

    files.sort(key=lambda f: (f.archived, -f.date_added, f.filename.casefold()))

    return GBModInfo(
        mod_id=int(data.get("_idRow") or mod_id),
        name=name,
        author=author,
        profile_url=profile_url,
        date_added=int(data.get("_tsDateAdded") or 0),
        date_modified=int(data.get("_tsDateModified") or 0),
        date_updated=int(data.get("_tsDateUpdated") or 0),
        files=files,
    )


def fetch_mod_info(mod_id: int, timeout: float = 15.0) -> GBModInfo:
    """Fetch mod metadata and downloadable files from GameBanana API v11."""
    url = f"https://gamebanana.com/apiv11/Mod/{mod_id}/ProfilePage"
    data = _fetch_json(url, timeout=timeout)
    return parse_mod_profile_payload(data, mod_id)


def download_file(
    url: str,
    dest_path: Path,
    progress_cb: Callable[[int, int], None] | None = None,
    timeout: float = 120.0,
) -> Path:
    """Stream a remote file to dest_path, optionally reporting (bytes_read, total_bytes)."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_build_ssl_context()) as resp:
            total = int(resp.headers.get("Content-Length") or 0)
            downloaded = 0
            with dest_path.open("wb") as out:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    out.write(chunk)
                    downloaded += len(chunk)
                    if progress_cb is not None:
                        progress_cb(downloaded, total)
    except urllib.error.HTTPError as exc:
        if exc.code in (404, 410):
            raise GameBananaUnavailableError(
                f"Download HTTP {exc.code}: {exc.reason}"
            ) from exc
        raise GameBananaError(f"Download HTTP {exc.code}: {exc.reason}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise GameBananaError(f"Download failed: {exc}") from exc
    return dest_path


def evaluate_mod_update(mod: ModEntry, info: GBModInfo) -> UpdateCheckResult:
    """Compare a local ModEntry's source metadata against remote GBModInfo."""
    assert mod.source is not None
    active_files = [f for f in info.files if not f.archived]
    newer_files = [f for f in active_files if f.date_added > mod.source.file_ts]
    installed_active = any(f.file_id == mod.source.file_id and not f.archived for f in info.files)
    remote_mod_ts = max(info.date_updated, info.date_modified)

    if newer_files:
        return UpdateCheckResult(
            mod_id=mod.mod_id,
            info=info,
            has_update=True,
            reason=f"{len(newer_files)} newer file(s) uploaded",
            newer_files=newer_files,
        )
    if not installed_active and active_files:
        return UpdateCheckResult(
            mod_id=mod.mod_id,
            info=info,
            has_update=True,
            reason="Installed file was archived or replaced",
            newer_files=active_files,
        )
    if remote_mod_ts > mod.source.mod_ts:
        return UpdateCheckResult(
            mod_id=mod.mod_id,
            info=info,
            has_update=True,
            reason="Mod page updated since last download",
            newer_files=[],
        )
    return UpdateCheckResult(
        mod_id=mod.mod_id,
        info=info,
        has_update=False,
        reason="Up to date",
        newer_files=[],
    )


def check_mod_update(mod: ModEntry, timeout: float = 15.0) -> UpdateCheckResult:
    """Fetch remote metadata and check whether mod has an update."""
    if mod.source is None:
        return UpdateCheckResult(
            mod_id=mod.mod_id,
            info=None,
            has_update=False,
            reason="Not tracked from GameBanana",
            newer_files=[],
        )
    try:
        info = fetch_mod_info(mod.source.mod_id, timeout=timeout)
    except GameBananaError as exc:
        return UpdateCheckResult(
            mod_id=mod.mod_id,
            info=None,
            has_update=False,
            reason="Check failed",
            newer_files=[],
            error=str(exc),
        )
    return evaluate_mod_update(mod, info)
