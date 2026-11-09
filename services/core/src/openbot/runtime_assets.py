"""Runtime asset locator supporting both installed wheels and repo checkout."""

from __future__ import annotations

import hashlib
import importlib.resources
import json
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def bundle_runtime_assets_into_package(repo_root: Path, target_site_packages: Path) -> Path:
    """Copy openbot package and bundled runtime assets into an isolated site-packages directory."""
    src_pkg = repo_root / "services" / "core" / "src" / "openbot"
    dst_pkg = target_site_packages / "openbot"
    if dst_pkg.exists():
        shutil.rmtree(dst_pkg)
    shutil.copytree(
        src_pkg,
        dst_pkg,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "* 2.*"),
    )
    bundled_root = dst_pkg / "_bundled"
    for rel_dir, pattern in (
        ("contracts", "*.schema.json"),
        ("db/migrations", "*"),
        ("components/locks", "*.json"),
        ("packaging", "runtime-assets.json"),
        ("services/mcp_fixture", "read_server.py"),
    ):
        src_dir = repo_root / rel_dir
        dst_dir = bundled_root / rel_dir
        if src_dir.is_dir():
            dst_dir.mkdir(parents=True, exist_ok=True)
            for src_file in src_dir.glob(pattern):
                if src_file.is_file() and not src_file.name.endswith(" 2.json"):
                    shutil.copy2(src_file, dst_dir / src_file.name)
    return dst_pkg


def resolve_runtime_asset_root(explicit_root: Path | None = None) -> Path:
    """Locate bundled contracts/migrations/locks via importlib.resources or repo root fallback."""
    if explicit_root is not None:
        return explicit_root.resolve()
    try:
        pkg_files = importlib.resources.files("openbot")
        bundled = Path(str(pkg_files.joinpath("_bundled")))
        if (bundled / "contracts").is_dir() and (bundled / "db" / "migrations").is_dir():
            return bundled.resolve()
    except Exception:
        pass
    return Path(__file__).resolve().parents[4]


def resolve_contracts_dir(explicit_dir: Path | None = None) -> Path:
    if explicit_dir is not None and explicit_dir.is_dir():
        return explicit_dir.resolve()
    return resolve_runtime_asset_root() / "contracts"


def resolve_migrations_dir(explicit_dir: Path | None = None) -> Path:
    if explicit_dir is not None and explicit_dir.is_dir():
        return explicit_dir.resolve()
    return resolve_runtime_asset_root() / "db" / "migrations"


@dataclass(frozen=True, slots=True)
class ExternalRuntimeAssetSpec:
    relative_path: str
    sha256: str
    executable: bool = False


class ManagedExternalRuntimeInstaller:
    """Install and verify versioned external Python runtime assets outside .app (ADR-0021 / I1)."""

    def __init__(self, runtime_root: Path) -> None:
        self._root = runtime_root.resolve()

    def install_versioned_runtime(
        self,
        *,
        version: str,
        arch: str,
        assets: dict[str, bytes],
        manifest: dict[str, Any],
    ) -> Path:
        if arch != "darwin_arm64":
            raise PermissionError(f"UNSUPPORTED_RUNTIME_ARCH: {arch}")
        if not version or "/" in version or ".." in version or "\\" in version:
            raise PermissionError(f"INVALID_RUNTIME_VERSION: {version}")
        if manifest.get("version") != version or manifest.get("arch") != arch:
            raise PermissionError("RUNTIME_MANIFEST_VERSION_OR_ARCH_MISMATCH")
        if manifest.get("allow_silent_download", False):
            raise PermissionError("SILENT_FIRST_USE_DOWNLOAD_FORBIDDEN")

        expected_files = manifest.get("files")
        if not isinstance(expected_files, dict) or not expected_files:
            raise PermissionError("RUNTIME_MANIFEST_FILES_EMPTY")

        version_dir = (self._root / "versions" / version).resolve()
        if not version_dir.is_relative_to(self._root):
            raise PermissionError("RUNTIME_PATH_TRAVERSAL_FORBIDDEN")
        version_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

        for rel_path, expected_sha in expected_files.items():
            if (
                not isinstance(rel_path, str)
                or rel_path.startswith("/")
                or ".." in Path(rel_path).parts
            ):
                raise PermissionError(f"RUNTIME_ASSET_PATH_TRAVERSAL: {rel_path}")
            if rel_path not in assets:
                raise PermissionError(f"RUNTIME_ASSET_MISSING: {rel_path}")
            raw = assets[rel_path]
            actual_sha = hashlib.sha256(raw).hexdigest()
            if actual_sha != expected_sha:
                raise PermissionError(f"RUNTIME_ASSET_SHA256_MISMATCH: {rel_path}")
            target = (version_dir / rel_path).resolve()
            if not target.is_relative_to(version_dir):
                raise PermissionError(f"RUNTIME_ASSET_ESCAPE: {rel_path}")
            if target.exists() and target.is_symlink():
                raise PermissionError(f"RUNTIME_ASSET_SYMLINK_FORBIDDEN: {rel_path}")
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            target.write_bytes(raw)
            target.chmod(0o700 if rel_path.startswith("bin/") else 0o600)

        manifest_file = version_dir / "runtime-manifest.json"
        manifest_file.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
        return version_dir
