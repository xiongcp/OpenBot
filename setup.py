"""Setuptools build hook bundling contracts, migrations, and lockfiles into wheel data (I1)."""

import shutil
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py


class BundleRuntimeAssetsBuildPy(build_py):
    def run(self) -> None:
        super().run()
        repo_root = Path(__file__).resolve().parent
        bundled_root = Path(self.build_lib) / "openbot" / "_bundled"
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
                    if src_file.is_file():
                        shutil.copy2(src_file, dst_dir / src_file.name)


setup(cmdclass={"build_py": BundleRuntimeAssetsBuildPy})
