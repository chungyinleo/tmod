"""Archive extractor detection and safe mod extraction."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import zipfile

EXTRACTOR_CANDIDATES: dict[str, list[str]] = {
    "7z": ["7zz", "7z", "7za", "unar"],
    "rar": ["unar", "unrar", "7zz"],
    "zip": ["7zz", "7z", "7za", "unar", "unzip"],
}


class ArchiveError(RuntimeError):
    """Raised when an archive cannot be extracted safely."""


def detect_extractors() -> dict[str, str]:
    """Detect installed archive extractors, prioritizing 7zz and unar plus standard names."""
    detected: dict[str, str] = {}
    for fmt, candidates in EXTRACTOR_CANDIDATES.items():
        for cmd in candidates:
            resolved = shutil.which(cmd)
            if resolved:
                detected[fmt] = resolved
                break
    if "zip" not in detected:
        detected["zip"] = "builtin"
    return detected


def is_supported_archive(path: Path) -> bool:
    """Return True if path has a supported archive extension."""
    if not path.is_file():
        return False
    try:
        _archive_format(path)
        return True
    except ArchiveError:
        return False


def archive_stem(path: Path) -> str:
    """Return filename without archive suffix (including compound .tar.* suffixes)."""
    name = path.name
    lower = name.lower()
    for ext in (".tar.gz", ".tar.xz", ".tar.bz2"):
        if lower.endswith(ext):
            return name[: -len(ext)]
    return path.stem


def _archive_format(archive_path: Path) -> str:
    name = archive_path.name.lower()
    if name.endswith((".tar.gz", ".tgz", ".tar.xz", ".txz", ".tar.bz2", ".tbz2", ".tar")):
        return "tar"
    if name.endswith(".7z"):
        return "7z"
    if name.endswith(".rar"):
        return "rar"
    if name.endswith(".zip"):
        return "zip"
    raise ArchiveError(f"Unsupported archive format: {archive_path.name}")


def _tool_kind(cmd_path: str) -> str:
    return Path(cmd_path).name.lower()


def _run_external_extractor(cmd: str, archive_path: Path, stage_dir: Path) -> None:
    kind = _tool_kind(cmd)
    if kind in ("7zz", "7z", "7za"):
        argv = [cmd, "x", "-y", "-bd", f"-o{stage_dir}", "--", str(archive_path)]
    elif kind == "unar":
        argv = [cmd, "-f", "-D", "-o", str(stage_dir), str(archive_path)]
    elif kind == "unrar":
        argv = [cmd, "x", "-o+", "-y", str(archive_path), f"{stage_dir}/"]
    elif kind == "unzip":
        argv = [cmd, "-o", "-q", str(archive_path), "-d", str(stage_dir)]
    else:
        raise ArchiveError(f"Unknown extractor binary configured: {cmd}")

    proc = subprocess.run(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
        raise ArchiveError(f"Extraction failed with {kind}: {detail}")


def _extract_zip_builtin(archive_path: Path, stage_dir: Path) -> None:
    resolved_stage = stage_dir.resolve()
    with zipfile.ZipFile(archive_path, "r") as zf:
        for member in zf.infolist():
            target = (stage_dir / member.filename).resolve()
            if target != resolved_stage and resolved_stage not in target.parents:
                raise ArchiveError(f"Unsafe path in zip archive: {member.filename}")
        zf.extractall(stage_dir)


def _extract_tar_builtin(archive_path: Path, stage_dir: Path) -> None:
    resolved_stage = stage_dir.resolve()
    with tarfile.open(archive_path, "r:*") as tf:
        for member in tf.getmembers():
            target = (stage_dir / member.name).resolve()
            if target != resolved_stage and resolved_stage not in target.parents:
                raise ArchiveError(f"Unsafe path in tar archive: {member.name}")
            if member.issym() or member.islnk():
                raise ArchiveError(f"Unsupported symlink in archive: {member.name}")
        tf.extractall(stage_dir)


def _sanitize_extracted_tree(stage_dir: Path) -> None:
    """Reject symlinks escaping staging and drop OS junk directories/files."""
    resolved_stage = stage_dir.resolve()
    for macosx in list(stage_dir.rglob("__MACOSX")):
        if macosx.is_dir():
            shutil.rmtree(macosx, ignore_errors=True)
    for ds_store in list(stage_dir.rglob(".DS_Store")):
        if ds_store.is_file():
            ds_store.unlink(missing_ok=True)

    for path in stage_dir.rglob("*"):
        if path.is_symlink():
            target = path.resolve()
            if target != resolved_stage and resolved_stage not in target.parents:
                raise ArchiveError(f"Archive contains unsafe external symlink: {path.name}")


def _unwrap_single_root_dir(stage_dir: Path) -> Path:
    """If archive extracted a single wrapper directory with no sibling files, unwrap one level."""
    entries = [p for p in stage_dir.iterdir() if p.name not in ("__MACOSX", ".DS_Store")]
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    return stage_dir


def extract_archive_to_dir(
    archive_path: Path,
    dest_mod_dir: Path,
    extractors: dict[str, str],
) -> None:
    """Extract archive_path safely into dest_mod_dir (which must not already exist).

    Normalizes a single wrapper directory so files live directly under dest_mod_dir,
    guaranteeing nothing is ever placed in dest_mod_dir.parent (<author>/*.ini).
    """
    if dest_mod_dir.exists():
        raise ArchiveError(f"Destination already exists: {dest_mod_dir}")

    fmt = _archive_format(archive_path)
    with tempfile.TemporaryDirectory(prefix="modman_stage_") as tmp:
        stage_dir = Path(tmp) / "stage"
        stage_dir.mkdir()

        if fmt == "tar":
            _extract_tar_builtin(archive_path, stage_dir)
        elif fmt == "zip":
            cmd = extractors.get("zip", "builtin")
            if cmd == "builtin":
                _extract_zip_builtin(archive_path, stage_dir)
            else:
                _run_external_extractor(cmd, archive_path, stage_dir)
        else:
            cmd = extractors.get(fmt)
            if not cmd:
                raise ArchiveError(
                    f"No extractor configured/found for .{fmt} archives (install 7zz or unar)."
                )
            _run_external_extractor(cmd, archive_path, stage_dir)

        _sanitize_extracted_tree(stage_dir)
        content_root = _unwrap_single_root_dir(stage_dir)
        if not any(content_root.iterdir()):
            raise ArchiveError("Archive extracted cleanly but contained no files.")

        dest_mod_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(content_root), str(dest_mod_dir))

    # Defensive assertion: never allow .ini files directly inside the author directory.
    author_dir = dest_mod_dir.parent
    stray_inis = [p for p in author_dir.iterdir() if p.is_file() and p.suffix.lower() == ".ini"]
    if stray_inis:
        raise ArchiveError(
            f"Safety check failed: unexpected .ini files in author folder {author_dir}"
        )


def stage_folder_to_dir(src_dir: Path, dest_mod_dir: Path) -> None:
    """Copy an existing mod directory safely into dest_mod_dir (which must not exist)."""
    if not src_dir.is_dir():
        raise ArchiveError(f"Source directory does not exist: {src_dir}")
    if dest_mod_dir.exists():
        raise ArchiveError(f"Destination already exists: {dest_mod_dir}")

    with tempfile.TemporaryDirectory(prefix="modman_stage_") as tmp:
        stage_dir = Path(tmp) / "stage"
        shutil.copytree(src_dir, stage_dir, symlinks=True)
        _sanitize_extracted_tree(stage_dir)
        content_root = _unwrap_single_root_dir(stage_dir)
        if not any(content_root.iterdir()):
            raise ArchiveError(f"Folder contains no mod files: {src_dir.name}")
        dest_mod_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(content_root), str(dest_mod_dir))

    author_dir = dest_mod_dir.parent
    stray_inis = [p for p in author_dir.iterdir() if p.is_file() and p.suffix.lower() == ".ini"]
    if stray_inis:
        raise ArchiveError(
            f"Safety check failed: unexpected .ini files in author folder {author_dir}"
        )
