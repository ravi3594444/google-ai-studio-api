"""Safe ZIP validation, deterministic packing, extraction, and prompt bundling."""

from __future__ import annotations

import hashlib
import os
import stat
import zipfile
from pathlib import Path
from typing import Any

MAX_ZIP_BYTES = 50 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 100 * 1024 * 1024
MAX_ZIP_FILES = 500

SKIP_DIR_NAMES = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".wrangler",
    ".pytest_cache",
    "dist",
    "build",
    ".next",
}

FORBIDDEN_SECRET_NAMES = {
    ".env",
    ".env.local",
    ".env.production",
    ".env.publish",
    ".dev.vars",
}

FORBIDDEN_SECRET_EXTS = {".pem", ".key", ".p12", ".pfx"}


class ZipSecurityError(ValueError):
    """Raised when a ZIP archive fails integrity or safety validation."""


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_unsafe_zip_member(name: str) -> str | None:
    if "\x00" in name:
        return "contains null byte"
    normalized = name.replace("\\", "/")
    if normalized.startswith("/") or normalized.startswith("//"):
        return "absolute path"
    if len(normalized) >= 2 and normalized[1] == ":" and normalized[0].isalpha():
        return "drive-letter path"
    parts = [p for p in normalized.split("/") if p]
    if ".." in parts:
        return "parent traversal segment ('..')"
    return None


def _is_symlink_info(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0o170000
    return mode == stat.S_IFLNK


def validate_zip_file(
    zip_path: Path,
    max_bytes: int = MAX_ZIP_BYTES,
    max_uncompressed: int = MAX_UNCOMPRESSED_BYTES,
    max_files: int = MAX_ZIP_FILES,
) -> dict[str, Any]:
    if not zip_path.is_file():
        raise ZipSecurityError(f"ZIP file not found: {zip_path}")

    zip_size = zip_path.stat().st_size
    if zip_size == 0:
        raise ZipSecurityError("ZIP file is empty")
    if zip_size > max_bytes:
        raise ZipSecurityError(f"ZIP size ({zip_size} bytes) exceeds max limit ({max_bytes} bytes)")

    files: list[str] = []
    total_uncompressed = 0

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            infos = zf.infolist()
            if len(infos) == 0:
                raise ZipSecurityError("ZIP archive contains no entries")
            for info in infos:
                reason = _is_unsafe_zip_member(info.filename)
                if reason:
                    raise ZipSecurityError(f"Unsafe ZIP member '{info.filename}': {reason}")
                if _is_symlink_info(info):
                    raise ZipSecurityError(f"Symlink entries are forbidden in ZIP: '{info.filename}'")
                if info.is_dir():
                    continue
                files.append(info.filename.replace("\\", "/"))
                if len(files) > max_files:
                    raise ZipSecurityError(f"ZIP contains too many files (>{max_files})")
                if info.file_size < 0:
                    raise ZipSecurityError(f"Negative file size in ZIP member: '{info.filename}'")
                total_uncompressed += info.file_size
                if total_uncompressed > max_uncompressed:
                    raise ZipSecurityError(
                        f"ZIP uncompressed size ({total_uncompressed} bytes) exceeds max limit ({max_uncompressed} bytes)"
                    )
    except zipfile.BadZipFile as exc:
        raise ZipSecurityError(f"Invalid ZIP archive: {exc}") from exc

    return {
        "path": str(zip_path.resolve()),
        "sha256": sha256_file(zip_path),
        "bytes": zip_size,
        "file_count": len(files),
        "uncompressed_bytes": total_uncompressed,
        "files": sorted(files),
    }


def _should_skip_file(rel_path: Path) -> bool:
    for part in rel_path.parts[:-1]:
        if part in SKIP_DIR_NAMES:
            return True
    name = rel_path.name
    if name in FORBIDDEN_SECRET_NAMES:
        return True
    if name.startswith(".env.") and name != ".env.example":
        return True
    if rel_path.suffix.lower() in FORBIDDEN_SECRET_EXTS:
        return True
    return False


def pack_directory_to_zip(
    source_dir: Path,
    out_zip: Path,
    max_bytes: int = MAX_ZIP_BYTES,
    max_uncompressed: int = MAX_UNCOMPRESSED_BYTES,
    max_files: int = MAX_ZIP_FILES,
) -> dict[str, Any]:
    src = source_dir.resolve()
    if not src.is_dir():
        raise ZipSecurityError(f"Source directory does not exist: {source_dir}")

    out_zip.parent.mkdir(parents=True, exist_ok=True)
    candidates: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(src):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIR_NAMES)
        current = Path(dirpath)
        for filename in sorted(filenames):
            full_path = current / filename
            rel = full_path.relative_to(src)
            if _should_skip_file(rel):
                continue
            if full_path.is_symlink():
                continue
            if full_path.resolve() == out_zip.resolve():
                continue
            candidates.append((rel.as_posix(), full_path))

    if not candidates:
        raise ZipSecurityError(f"No packable files found in directory: {source_dir}")
    if len(candidates) > max_files:
        raise ZipSecurityError(f"Directory has too many packable files ({len(candidates)} > {max_files})")

    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname, file_path in candidates:
            info = zipfile.ZipInfo(filename=arcname, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            zf.writestr(info, file_path.read_bytes())

    return validate_zip_file(
        out_zip,
        max_bytes=max_bytes,
        max_uncompressed=max_uncompressed,
        max_files=max_files,
    )


def safe_extract_zip(
    zip_path: Path,
    dest_dir: Path,
    overwrite: bool = False,
    max_bytes: int = MAX_ZIP_BYTES,
    max_uncompressed: int = MAX_UNCOMPRESSED_BYTES,
    max_files: int = MAX_ZIP_FILES,
) -> dict[str, Any]:
    meta = validate_zip_file(
        zip_path,
        max_bytes=max_bytes,
        max_uncompressed=max_uncompressed,
        max_files=max_files,
    )
    dest_root = dest_dir.resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    extracted_files: list[str] = []

    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            rel = info.filename.replace("\\", "/")
            target = (dest_root / rel).resolve()
            if not target.is_relative_to(dest_root):
                raise ZipSecurityError(f"Zip Slip blocked during extraction: '{info.filename}'")
            if target.exists() and not overwrite:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src_stream, target.open("wb") as dst_stream:
                while True:
                    chunk = src_stream.read(65536)
                    if not chunk:
                        break
                    dst_stream.write(chunk)
            extracted_files.append(rel)

    return {
        "dest_dir": str(dest_root),
        "extracted_count": len(extracted_files),
        "extracted_files": sorted(extracted_files),
        "zip_sha256": meta["sha256"],
        "zip_bytes": meta["bytes"],
    }


def build_prompt_bundle(extracted_dir: Path, max_chars: int = 24000) -> str:
    """Create a structured multi-file text bundle when UI file upload is unavailable."""
    root = extracted_dir.resolve()
    if not root.is_dir():
        return ""

    file_paths = sorted(p for p in root.rglob("*") if p.is_file())
    lines: list[str] = [
        "### Imported Project Files",
        "Recreate or update this project using the exact file layout below:",
        "",
    ]
    used = sum(len(x) + 1 for x in lines)
    text_exts = {
        ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".json", ".html", ".css",
        ".md", ".txt", ".py", ".yml", ".yaml", ".toml", ".svg", ".env.example",
    }

    for path in file_paths:
        rel = path.relative_to(root).as_posix()
        if path.suffix.lower() not in text_exts and path.name != "package.json":
            summary = f"- `{rel}` (binary/non-text, {path.stat().st_size} bytes)"
            if used + len(summary) + 1 > max_chars:
                lines.append("... (truncated due to prompt bundle budget)")
                break
            lines.append(summary)
            used += len(summary) + 1
            continue
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        block = f"#### File: `{rel}`\n```\n{content}\n```\n"
        if used + len(block) > max_chars:
            remaining = max_chars - used - 64
            if remaining > 120:
                lines.append(f"#### File: `{rel}` (truncated)\n```\n{content[:remaining]}\n```\n")
            lines.append("... (remaining files omitted due to prompt bundle budget)")
            break
        lines.append(block)
        used += len(block)

    return "\n".join(lines).strip()
