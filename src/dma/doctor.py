"""Environment checks behind `dma doctor`."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path

from dma.config import load_config

REQUIRED_JAVA = 17
REQUIRED_PYTHON = (3, 11)
PINNED = {"pyspark": "4.0.1", "delta-spark": "4.0.1"}


@dataclass(frozen=True)
class Check:
    status: str  # "ok" | "warn" | "FAIL"
    name: str
    detail: str = ""

    def line(self) -> str:
        return f"{self.status:<5} {self.name}" + (f"  ({self.detail})" if self.detail else "")


def run_checks(config_path: Path | str, env_file: Path | str | None) -> list[Check]:
    checks = [_python(), _java(), *(_package(name, want) for name, want in PINNED.items())]
    try:
        settings = load_config(config_path, env_file=env_file)
    except Exception as exc:  # report every config problem as one failed check
        return [*checks, Check("FAIL", "config", f"{config_path}: {exc}")]
    checks.append(
        Check("ok", "config", f"{config_path}, table_format={settings.config.table_format}")
    )
    for name, value in (
        ("ANTHROPIC_API_KEY", settings.secrets.anthropic_api_key),
        ("OPENAI_API_KEY", settings.secrets.openai_api_key),
    ):
        checks.append(
            Check("ok", f"{name} set")
            if value
            else Check("warn", f"{name} missing", "add it to .env")
        )
    return checks


def _python() -> Check:
    found = sys.version_info[:2]
    label = f"python {found[0]}.{found[1]}"
    return Check("ok" if found == REQUIRED_PYTHON else "FAIL", label)


def _java() -> Check:
    home = os.environ.get("JAVA_HOME")
    java = str(Path(home) / "bin" / "java") if home else shutil.which("java")
    hint = f"set JAVA_HOME to a Java {REQUIRED_JAVA} home, e.g. $(brew --prefix openjdk@17)"
    if java is None or not Path(java).exists():
        return Check("FAIL", "java", f"not found; {hint}")
    try:
        proc = subprocess.run([java, "-version"], capture_output=True, text=True, timeout=30)
    except OSError as exc:
        return Check("FAIL", "java", f"{exc}; {hint}")
    match = re.search(r'version "(\d+)', proc.stderr + proc.stdout)
    if proc.returncode != 0 or match is None:
        return Check("FAIL", "java", f"{java} did not report a version; {hint}")
    major = int(match.group(1))
    if major != REQUIRED_JAVA:
        return Check("FAIL", f"java {major}", f"Java {REQUIRED_JAVA} required; {hint}")
    return Check("ok", f"java {major}", java)


def _package(name: str, want: str) -> Check:
    try:
        found = metadata.version(name)
    except metadata.PackageNotFoundError:
        return Check("FAIL", name, "not installed; run uv sync")
    return Check("ok" if found == want else "FAIL", f"{name} {found}", f"pinned {want}")
