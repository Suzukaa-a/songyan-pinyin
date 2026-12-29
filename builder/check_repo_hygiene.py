#!/usr/bin/env python3
"""Verify license, provenance lockfile, privacy hygiene, and schema YAML syntax."""

from __future__ import annotations

import json
import pathlib
import re
import subprocess
import sys

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
RX_LOCAL_HOME = re.compile(r"(/Users/[A-Za-z0-9._-]+/|/home/[A-Za-z0-9._-]+/)")
SKIP_LOCAL_PATH_FILES = {
    ".github/workflows/ci.yml",
    "builder/check_repo_hygiene.py",
}


def main() -> int:
    # 1. Verify LICENSE is verbatim GNU GPLv3 and README declares GPL-3.0-only
    lic = (ROOT / "LICENSE").read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "GNU GENERAL PUBLIC LICENSE" in lic, "LICENSE missing GPLv3 header"
    assert "Version 3, 29 June 2007" in lic, "LICENSE missing GPLv3 version line"
    assert "GPL-3.0-only" in readme, "README.md missing GPL-3.0-only declaration"

    # 2. Verify DATA_SOURCES.lock is valid JSON and free of .local/ paths
    lock_txt = (ROOT / "DATA_SOURCES.lock").read_text(encoding="utf-8")
    lock = json.loads(lock_txt)
    assert lock.get("schema_version") == 2, "Unexpected DATA_SOURCES.lock schema_version"
    assert ".local/" not in lock_txt, "DATA_SOURCES.lock must not reference .local/"

    # 3. Verify NOTICE is free of .local/ paths
    notice_txt = (ROOT / "NOTICE").read_text(encoding="utf-8")
    assert ".local/" not in notice_txt, "NOTICE must not reference .local/"

    # 4. Verify zero hardcoded personal local paths across tracked files
    tracked = subprocess.check_output(["git", "-C", str(ROOT), "ls-files"], text=True).splitlines()
    bad_paths = []
    for rel_path in tracked:
        if rel_path in SKIP_LOCAL_PATH_FILES:
            continue
        file_path = ROOT / rel_path
        if not file_path.is_file():
            continue
        txt = file_path.read_text(encoding="utf-8", errors="ignore")
        for idx, line in enumerate(txt.splitlines(), 1):
            if RX_LOCAL_HOME.search(line):
                bad_paths.append(f"{rel_path}:{idx}: {line.strip()[:120]}")
    assert not bad_paths, "Hardcoded local home paths found:\n" + "\n".join(bad_paths)

    # 5. Parse all schema YAML files (skipping Rime dict TSV bodies after `...`)
    for yp in sorted((ROOT / "schema").rglob("*.yaml")):
        raw = yp.read_text(encoding="utf-8")
        if yp.name.endswith(".dict.yaml"):
            docs = list(yaml.safe_load_all(raw.split("\n...\n", 1)[0]))
            assert any(isinstance(d, dict) and "name" in d for d in docs), f"Invalid dict header: {yp}"
        else:
            parsed = yaml.safe_load(raw)
            assert isinstance(parsed, dict), f"Expected YAML mapping in {yp}"

    print(
        f"[hygiene] Checked {len(tracked)} tracked files, LICENSE, DATA_SOURCES.lock, NOTICE, and schema YAML: OK"
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as exc:
        print(f"[hygiene] FAILED: {exc}", file=sys.stderr)
        sys.exit(1)
