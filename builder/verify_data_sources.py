"""
Strict DATA_SOURCES.lock verifier for songyan-pinyin builders.

Verifies:
  1. Every local static artifact in DATA_SOURCES.lock matches its recorded SHA-256.
  2. Zero NonCommercial (NC) or known upstream-NC datasets exist anywhere in DATA_SOURCES.lock.
  3. Every corpus source ID recorded inside a mined snapshot is registered in DATA_SOURCES.lock.
  4. Optionally (--strict-permissive) refuses any source marked 'needs_user_review'.

Usage:
  python3 builder/verify_data_sources.py [--mined .local/v3_out/v3_native13b_em350m.json.gz] [--strict-permissive]
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOCK_PATH = ROOT / "DATA_SOURCES.lock"
SOURCES_DIR = ROOT / ".local/sources"

# Datasets whose upstream licenses are NonCommercial (even if re-uploaded under a permissive tag).
PROHIBITED_UPSTREAM_NC_PATTERNS = (
    re.compile(r"wenetspeech", re.IGNORECASE),
    re.compile(r"legco[-_]?yue", re.IGNORECASE),
    re.compile(r"jackyhocl/legco", re.IGNORECASE),
    re.compile(r"taurenmountain/wenetspeech", re.IGNORECASE),
)
NC_LICENSE_RE = re.compile(r"(?:^|[^a-z])nc(?:$|[^a-z])|noncommercial|non-commercial", re.IGNORECASE)


def _check_zero_nc(lock: dict) -> None:
    violations: list[str] = []
    for section in ("local_artifacts", "auditor_models", "corpora"):
        for rec in lock.get(section, []):
            rec_id = str(rec.get("id", ""))
            lic = str(rec.get("license", ""))
            repo_or_url = " ".join(str(rec.get(k, "")) for k in ("id", "repo", "url", "file", "notes"))
            if NC_LICENSE_RE.search(lic):
                violations.append(f"{section}:{rec_id} has NC license {lic!r}")
            for pat in PROHIBITED_UPSTREAM_NC_PATTERNS:
                if pat.search(repo_or_url):
                    violations.append(
                        f"{section}:{rec_id} matches prohibited upstream-NC source ({pat.pattern})"
                    )
            if rec.get("license_status") != "verified_permissive":
                violations.append(
                    f"{section}:{rec_id} is not verified_permissive ({rec.get('license_status')!r})"
                )
    if violations:
        raise ValueError("Zero-NC compliance audit failed:\n  - " + "\n  - ".join(violations))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_lock(
    mined_sources: dict | None = None,
    strict_permissive: bool = False,
    check_local_files: bool = True,
) -> dict:
    lock = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    # 0. Enforce Zero-NC compliance across all registered sources
    _check_zero_nc(lock)
    # 1. Verify local static artifacts when present/requested
    verified_local = 0
    if check_local_files:
        for art in lock.get("local_artifacts", []):
            p = SOURCES_DIR / art["file"]
            if not p.is_file():
                raise FileNotFoundError(f"Missing locked local source: {p}")
            got = sha256_file(p)
            if got != art["sha256"]:
                raise ValueError(f"SHA-256 mismatch for {art['file']}: expected {art['sha256']}, got {got}")
            verified_local += 1

    corpora_by_id = {c["id"]: c for c in lock.get("corpora", [])}
    flagged: list[str] = []
    if mined_sources:
        for sid in mined_sources:
            # Handle sharded keys like 'fineweb2-0' or 'lccc-1'
            base_id = sid.split("-", 1)[0]
            rec = corpora_by_id.get(sid) or corpora_by_id.get(base_id)
            if rec is None:
                raise ValueError(f"Unregistered corpus source in mined data: {sid!r} (add to DATA_SOURCES.lock first)")
            if rec.get("license_status") != "verified_permissive":
                flagged.append(f"{sid} ({rec['repo']}: {rec['license']})")
        if strict_permissive and flagged:
            raise ValueError(
                "Strict permissive mode refused datasets marked needs_user_review:\n  - " + "\n  - ".join(flagged)
            )
    return {
        "local_artifacts_verified": verified_local,
        "corpora_registered": len(corpora_by_id),
        "nc_audit": "clean",
        "flagged_needs_review": flagged,
    }


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--mined", type=Path, default=None)
    p.add_argument("--strict-permissive", action="store_true")
    args = p.parse_args()

    mined_sources = None
    if args.mined:
        if args.mined.suffix == ".gz":
            with gzip.open(args.mined, "rt", encoding="utf-8") as f:
                md = json.load(f)
        else:
            md = json.loads(args.mined.read_text(encoding="utf-8"))
        mined_sources = md.get("sources")
    res = verify_lock(mined_sources, strict_permissive=args.strict_permissive)
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
