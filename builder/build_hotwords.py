"""
Songyan Pinyin Hotwords End-to-End Builder, Signer & Verifier (GPL-3.0-only).

Implements Songyan's open, transparent, privacy-preserving hotword pipeline:
  1. Fetches clean-room entities and title streams from public sources.
  2. Deduplicates strictly against Songyan Pinyin's ~2.29M master lexicon (zero duplicates).
  3. Maintains a rolling lifecycle pool (`judgments/hotwords_pool.json`) with cross-source /
     multi-day admission and TTL decay so one-day clickbait never enters the dictionary.
  4. Resolves ~70% monophonic words deterministically via Songyan's Unihan table (0 LLM tokens),
     and audits + resolves polyphonic readings through multi-round OpenAI-compatible LLMs
     with persistent judgment caching (`judgments/hotwords_cache.json`).
  5. Calibrates weights safely below high-frequency master Top-1 words (zero hijacks).
  6. Writes `schema/dicts/songyan_hotwords.dict.yaml` (bundled in songyan-pinyin.zip) and
     rolling-release artifacts (`songyan_hotwords.dict.yaml.gz` + NIST FIPS 204 ML-DSA-65
     post-quantum signed `hotwords-manifest.json`).

Usage examples:
  # Local fetch + dedup + pool inspection (0 LLM calls):
  python3 builder/build_hotwords.py --master-zip .local/release_v1.0.5/songyan-pinyin.zip --no-llm --dry-run

  # Full build with LLM audit + ML-DSA-65 signing:
  python3 builder/build_hotwords.py --master-zip .local/release_v1.0.5/songyan-pinyin.zip \\
      --use-llm --release-dir .scratch/hotwords-dist --signing-key-env HOTWORDS_MLDSA65_PRIVATE_SEED

  # Generate a new ML-DSA-65 keypair (32B seed + 1952B public key):
  python3 builder/build_hotwords.py --keygen

  # Verify a signed release manifest + gzipped dictionary:
  python3 builder/build_hotwords.py --verify-dir .scratch/hotwords-dist --public-key-b64 <BASE64_PUBKEY>
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import gzip
import hashlib
import io
import json
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

import hotwords_llm as llm  # noqa: E402
import hotwords_pinyin as hp  # noqa: E402
import hotwords_sources as src  # noqa: E402
import mldsa65  # noqa: E402

DEFAULT_DICT_OUT = ROOT / "schema" / "dicts" / "songyan_hotwords.dict.yaml"
DEFAULT_POOL_PATH = ROOT / "judgments" / "hotwords_pool.json"
DEFAULT_CACHE_PATH = ROOT / "judgments" / "hotwords_cache.json"
DEFAULT_EN_DICT_OUT = ROOT / "schema" / "dicts" / "songyan_en_hotwords.dict.yaml"
DEFAULT_EN_POOL_PATH = ROOT / "judgments" / "hotwords_en_pool.json"
DEFAULT_EN_CACHE_PATH = ROOT / "judgments" / "hotwords_en_cache.json"
DEFAULT_EN_MASTER_DICT = ROOT / "schema" / "dicts" / "songyan_en.dict.yaml"
DEFAULT_RELEASE_DIR = ROOT / ".scratch" / "hotwords-release"

# High-frequency everyday words whose Top-1 slot must NEVER be hijacked by a hotword.
CORE_COLLISION_GUARD: list[tuple[str, str]] = [
    ("你好", "ni hao"),
    ("我们", "wo men"),
    ("今天", "jin tian"),
    ("可以", "ke yi"),
    ("什么", "shen me"),
    ("没有", "mei you"),
    ("因为", "yin wei"),
    ("所以", "suo yi"),
    ("需要", "xu yao"),
    ("时间", "shi jian"),
    ("知道", "zhi dao"),
    ("现在", "xian zai"),
    ("时候", "shi hou"),
    ("问题", "wen ti"),
    ("自己", "zi ji"),
    ("中国", "zhong guo"),
    ("北京", "bei jing"),
    ("上海", "shang hai"),
]

TIER_BASE_WEIGHTS: dict[str, int] = {
    "core": 4200,
    "trend": 2200,
    "niche": 900,
}

MAX_HOTWORDS = 2500
MAX_EN_HOTWORDS = 800
# Unadmitted single-source title candidates soak for at most 14 days; if they do not reappear
# or gain a second source within 14 days, they are evicted so one-day clickbait never piles up.
SOAK_TTL_DAYS = 14
# Active approved hotwords age out by tier when they stop appearing in trending sources.
ACTIVE_TTL_DAYS: dict[str, int] = {
    "core": 270,
    "trend": 120,
    "niche": 60,
}
# Smooth exponential recency weight decay after DECAY_GRACE_DAYS quiet days so stale hotwords
# gracefully yield ranking slots to fresh hotwords and everyday words before aging out.
DECAY_GRACE_DAYS = 14
DECAY_HALF_LIFE_DAYS: dict[str, float] = {
    "core": 90.0,
    "trend": 45.0,
    "niche": 25.0,
}
DECAY_FLOOR = 0.15
MAX_DROP_RATIO = 0.25


def recency_decay(age_days: int, tier: str) -> float:
    """Return smooth recency weight multiplier in [DECAY_FLOOR, 1.0]."""
    if age_days <= DECAY_GRACE_DAYS:
        return 1.0
    half_life = DECAY_HALF_LIFE_DAYS.get(tier, DECAY_HALF_LIFE_DAYS["trend"])
    factor = 0.5 ** ((age_days - DECAY_GRACE_DAYS) / half_life)
    return max(DECAY_FLOOR, round(factor, 4))


def calibrate_hotword_weight(
    p_useful: float,
    tier: str,
    days_seen: int,
    source_count: int,
    age_days: int,
    tag: str = "",
) -> int:
    """Compute raw weight from probability, persistence, breadth, category dampening, and smooth recency decay."""
    prob_base = int(round(1200 + max(0.0, min(1.0, (p_useful - 0.55) / 0.45)) * 3200))
    tier_floor = TIER_BASE_WEIGHTS.get(tier, 2200)
    days_bonus = min(max(days_seen, 1) * 80, 480)
    src_bonus = min(max(source_count, 1) * 200, 800)
    peak_w = max(prob_base, int(tier_floor * 0.85)) + days_bonus + src_bonus
    # Dampen commercial consumer apps so they never dominate ranking over everyday/tech/cultural terms.
    clean_tag = tag.split(":")[-1].strip().lower()
    cat_factor = 0.72 if clean_tag == "app" else 1.0
    return max(50, int(round(peak_w * cat_factor * recency_decay(age_days, tier))))


def prune_pool(
    pool: dict[str, dict[str, Any]],
    cache: llm.JudgmentCache,
    master_has_word: Any,
    today: dt.date,
    max_aged_out: int | None = None,
) -> dict[str, int]:
    """Enforce soaking TTL, tiered active aging, rejected eviction, and master-lexicon dedup."""
    stats = {"master_merged": 0, "rejected_evicted": 0, "soak_expired": 0, "aged_out": 0}
    aged_candidates: list[tuple[int, str]] = []
    for w in list(pool.keys()):
        if master_has_word(w):
            pool.pop(w, None)
            stats["master_merged"] += 1
            continue
        if cache.is_cached_rejected(w, today):
            pool.pop(w, None)
            stats["rejected_evicted"] += 1
            continue
        rec = pool[w]
        try:
            last_d = dt.date.fromisoformat(str(rec.get("last_seen", today.isoformat()))[:10])
            age_days = max(0, (today - last_d).days)
        except ValueError:
            age_days = 9999
        approved = cache.is_cached_approved(w)
        if approved is None or rec.get("admitted") is False:
            if age_days > SOAK_TTL_DAYS:
                pool.pop(w, None)
                stats["soak_expired"] += 1
        else:
            tier = str(approved.get("tier") or "trend")
            ttl = ACTIVE_TTL_DAYS.get(tier, ACTIVE_TTL_DAYS["trend"])
            if age_days > ttl:
                aged_candidates.append((age_days, w))
    # Drain expired active words oldest-first; optionally cap per-run evictions so synchronized
    # bootstrap cohorts age out smoothly instead of tripping the drop circuit breaker.
    aged_candidates.sort(key=lambda item: (-item[0], item[1]))
    limit = len(aged_candidates) if max_aged_out is None else max(0, max_aged_out)
    for _, w in aged_candidates[:limit]:
        pool.pop(w, None)
        stats["aged_out"] += 1
    return stats


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _deterministic_gzip(data: bytes) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, compresslevel=9, mtime=0) as gz:
        gz.write(data)
    return buf.getvalue()


def _canonical_manifest_payload(manifest: dict[str, Any]) -> bytes:
    """Canonical byte string signed by ML-DSA-65 and Ed25519 (excludes signature fields)."""
    unsigned = {k: v for k, v in manifest.items() if k not in ("mldsa65_sig", "ed25519_sig")}
    return json.dumps(unsigned, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _generate_mldsa65_keypair() -> tuple[str, str]:
    seed, pub = mldsa65.keygen()
    return base64.b64encode(seed).decode("ascii"), base64.b64encode(pub).decode("ascii")


def _generate_ed25519_keypair() -> tuple[str, str]:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    priv = Ed25519PrivateKey.generate()
    priv_raw = priv.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_raw = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return base64.b64encode(priv_raw).decode("ascii"), base64.b64encode(pub_raw).decode("ascii")


def _sign_mldsa65(payload: bytes, private_seed_b64: str) -> str:
    raw = base64.b64decode(private_seed_b64.strip())
    if len(raw) != mldsa65.SEED_BYTES:
        raise ValueError(f"Expected 32-byte raw ML-DSA-65 seed (got {len(raw)} bytes)")
    sig = mldsa65.sign(raw, payload, deterministic=True)
    return base64.b64encode(sig).decode("ascii")


def _sign_ed25519(payload: bytes, private_key_b64: str) -> str:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    raw = base64.b64decode(private_key_b64.strip())
    if len(raw) != 32:
        raise ValueError(f"Expected 32-byte raw Ed25519 private key (got {len(raw)} bytes)")
    sig = Ed25519PrivateKey.from_private_bytes(raw).sign(payload)
    return base64.b64encode(sig).decode("ascii")


def _verify_dict_gz_blob(
    release_dir: Path,
    file_name: str,
    expected_gz_size: int,
    expected_gz_sha256: str,
    expected_dict_sha256: str,
    expected_entry_count: int,
    label: str = "zh",
) -> None:
    if not file_name or "/" in file_name or "\\" in file_name or ".." in file_name:
        raise ValueError(f"[{label}] unsafe file name: {file_name!r}")
    gz_path = release_dir / file_name
    gz_bytes = gz_path.read_bytes()

    if len(gz_bytes) != expected_gz_size:
        raise ValueError(f"[{label}] gz_size_bytes mismatch")
    if _sha256_bytes(gz_bytes) != expected_gz_sha256:
        raise ValueError(f"[{label}] gz_sha256 mismatch")

    dict_bytes = gzip.decompress(gz_bytes)
    if _sha256_bytes(dict_bytes) != expected_dict_sha256:
        raise ValueError(f"[{label}] dict_sha256 mismatch")

    text = dict_bytes.decode("utf-8")
    in_body = False
    count = 0
    for line in text.splitlines():
        if not in_body:
            if line.strip() == "...":
                in_body = True
            continue
        s = line.strip()
        if s and not s.startswith("#"):
            count += 1
    if count != expected_entry_count:
        raise ValueError(f"[{label}] entry_count mismatch: header={expected_entry_count}, actual={count}")


def verify_signed_release(
    release_dir: Path,
    mldsa65_public_key_b64: str | None = None,
    ed25519_public_key_b64: str | None = None,
) -> dict[str, Any]:
    """Verify integrity (SHA-256, gzip round-trip, dict format) and hybrid ML-DSA-65 / Ed25519 signatures."""
    manifest_path = release_dir / "hotwords-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    canonical = _canonical_manifest_payload(manifest)
    if mldsa65_public_key_b64:
        sig_b64 = manifest.get("mldsa65_sig")
        if not sig_b64:
            raise ValueError("Manifest is missing mldsa65_sig")
        pub_raw = base64.b64decode(mldsa65_public_key_b64.strip())
        sig_raw = base64.b64decode(sig_b64.strip())
        if not mldsa65.verify(pub_raw, canonical, sig_raw):
            raise ValueError("ML-DSA-65 signature verification failed")

    if ed25519_public_key_b64:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        sig_b64 = manifest.get("ed25519_sig")
        if not sig_b64:
            raise ValueError("Manifest is missing ed25519_sig")
        pub_raw = base64.b64decode(ed25519_public_key_b64.strip())
        sig_raw = base64.b64decode(sig_b64.strip())
        Ed25519PublicKey.from_public_bytes(pub_raw).verify(sig_raw, canonical)

    _verify_dict_gz_blob(
        release_dir=release_dir,
        file_name=str(manifest["file"]),
        expected_gz_size=int(manifest["gz_size_bytes"]),
        expected_gz_sha256=str(manifest["gz_sha256"]),
        expected_dict_sha256=str(manifest["dict_sha256"]),
        expected_entry_count=int(manifest["entry_count"]),
        label="zh",
    )

    if manifest.get("en_file"):
        _verify_dict_gz_blob(
            release_dir=release_dir,
            file_name=str(manifest["en_file"]),
            expected_gz_size=int(manifest["en_gz_size_bytes"]),
            expected_gz_sha256=str(manifest["en_gz_sha256"]),
            expected_dict_sha256=str(manifest["en_dict_sha256"]),
            expected_entry_count=int(manifest["en_entry_count"]),
            label="en",
        )
    return manifest


def _resolve_signing_keys(args: argparse.Namespace) -> tuple[str, str]:
    """Load optional ML-DSA-65 seed and Ed25519 private key from file or env vars."""
    pqc_seed_b64 = ""
    if args.signing_key_file and args.signing_key_file.is_file():
        pqc_seed_b64 = args.signing_key_file.read_text(encoding="utf-8").strip()
    elif args.signing_key_env:
        pqc_seed_b64 = os.environ.get(args.signing_key_env, "").strip()

    ed_priv_b64 = ""
    if args.ed25519_key_file and args.ed25519_key_file.is_file():
        ed_priv_b64 = args.ed25519_key_file.read_text(encoding="utf-8").strip()
    elif args.ed25519_key_env:
        ed_priv_b64 = os.environ.get(args.ed25519_key_env, "").strip()

    return pqc_seed_b64, ed_priv_b64


def sign_release_dir(
    release_dir: Path,
    mldsa65_private_seed_b64: str | None = None,
    ed25519_private_key_b64: str | None = None,
) -> dict[str, Any]:
    """Verify payload integrity of an unsigned release dir, sign hotwords-manifest.json, and write it back."""
    pqc_seed = (mldsa65_private_seed_b64 or "").strip()
    ed_priv = (ed25519_private_key_b64 or "").strip()
    if not pqc_seed and not ed_priv:
        raise ValueError("At least one signing key (ML-DSA-65 or Ed25519) must be provided.")

    # Verify dictionary blobs against manifest hashes/entry counts before signing.
    manifest = verify_signed_release(release_dir)
    manifest.pop("mldsa65_sig", None)
    manifest.pop("ed25519_sig", None)
    manifest.pop("sig_algs", None)

    sig_algs: list[str] = []
    if pqc_seed:
        sig_algs.append("ML-DSA-65")
    if ed_priv:
        sig_algs.append("Ed25519")
    manifest["sig_algs"] = sig_algs

    canonical = _canonical_manifest_payload(manifest)
    if pqc_seed:
        manifest["mldsa65_sig"] = _sign_mldsa65(canonical, pqc_seed)
    if ed_priv:
        manifest["ed25519_sig"] = _sign_ed25519(canonical, ed_priv)

    manifest_path = release_dir / "hotwords-manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return manifest


def _load_master(args: argparse.Namespace) -> hp.MasterLexiconIndex:
    if args.master_lexicon:
        return hp.MasterLexiconIndex.from_lexicon_json(Path(args.master_lexicon))
    if args.master_zip:
        return hp.MasterLexiconIndex.from_release_zip(Path(args.master_zip))
    if args.master_dicts_dir:
        return hp.MasterLexiconIndex.from_dicts_dir(Path(args.master_dicts_dir))
    # Auto-detect local defaults
    default_lex = ROOT / ".local" / "v4_lexicon_standard.json"
    if default_lex.is_file():
        return hp.MasterLexiconIndex.from_lexicon_json(default_lex)
    zips = sorted((ROOT / ".local").glob("release_v*/songyan-pinyin.zip"), reverse=True)
    if zips:
        return hp.MasterLexiconIndex.from_release_zip(zips[0])
    raise FileNotFoundError(
        "No master lexicon found. Pass --master-zip, --master-lexicon, or --master-dicts-dir."
    )


def _load_pool(path: Path) -> dict[str, dict[str, Any]]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return dict(data.get("terms") or {})
    except Exception:
        return {}


def _save_pool(path: Path, pool: dict[str, dict[str, Any]], updated_at: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 1,
        "updated_at": updated_at,
        "terms": dict(sorted(pool.items())),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _count_existing_dict_entries(path: Path) -> int:
    if not path.is_file():
        return 0
    in_body = False
    n = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        if not in_body:
            if line.strip() == "...":
                in_body = True
            continue
        s = line.strip()
        if s and not s.startswith("#"):
            n += 1
    return n


def _load_existing_dict_keys(path: Path, col: int = 0, lower: bool = False) -> set[str]:
    if not path.is_file():
        return set()
    keys: set[str] = set()
    in_body = False
    for line in path.read_text(encoding="utf-8").splitlines():
        if not in_body:
            if line.strip() == "...":
                in_body = True
            continue
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        parts = s.split("\t")
        if len(parts) > col and parts[col].strip():
            key = parts[col].strip()
            keys.add(key.lower() if lower else key)
    return keys


def is_zh_admitted(
    rec: dict[str, Any],
    *,
    allow_bootstrap: bool = False,
    already_active: bool = False,
) -> bool:
    """Return whether a ZH pool record meets admission criteria or is already active."""
    if already_active or rec.get("admitted") is True:
        return True
    sources = list(rec.get("sources") or [])
    days_seen = int(rec.get("days_seen", 1))
    structured = bool(rec.get("structured"))
    mainland = bool(rec.get("mainland"))
    # Admission policy:
    # - Mainland structured entity boards (Baidu/Douban/Apple CN/Steam/WeRead): admit directly
    # - Multi-source (>=2) or multi-day (>=2) terms: admit directly
    # - During initial bootstrap, also admit title-extracted mainland terms so day-1 covers realtime news/tech
    # - Global zhwiki-only terms: require high views (>=20000) to avoid Taiwan/HK long-tail noise
    return (
        (structured and mainland)
        or len(sources) >= 2
        or days_seen >= 2
        or (allow_bootstrap and mainland)
        or (structured and float(rec.get("max_score", 0.0)) >= 20000.0)
    )


def is_en_admitted(
    rec: dict[str, Any],
    *,
    allow_bootstrap: bool = False,
    already_active: bool = False,
) -> bool:
    """Return whether an EN pool record meets admission criteria or is already active."""
    if already_active or rec.get("admitted") is True:
        return True
    sources = list(rec.get("sources") or [])
    days_seen = int(rec.get("days_seen", 1))
    return len(sources) >= 2 or days_seen >= 2 or allow_bootstrap


def assemble_active_zh_rows(
    pool: dict[str, dict[str, Any]],
    cache: llm.JudgmentCache,
    master: hp.MasterLexiconIndex,
    today: dt.date,
    *,
    existing_words: set[str] | None = None,
    allow_bootstrap: bool = False,
    max_entries: int = MAX_HOTWORDS,
) -> list[tuple[str, str, int]]:
    """Assemble active ZH hotword rows from pool + approved cache and bound overflow."""
    today_iso = today.isoformat()
    active_existing = existing_words or set()
    rows: list[tuple[str, str, int]] = []
    seen_words: set[str] = set()
    invalid_words: set[str] = set()

    for w, rec in pool.items():
        if master.has_word(w) or w in seen_words:
            continue
        approved = cache.is_cached_approved(w)
        if approved is None:
            continue
        # Already-active entries (including bootstrap-admitted ones) stay active until aged out
        # by prune_pool; previously aged-out entries re-entering from a single noisy sighting
        # must still pass the normal soaking/admission bar before resurrecting.
        if not is_zh_admitted(
            rec,
            allow_bootstrap=allow_bootstrap,
            already_active=w in active_existing,
        ):
            continue
        py = str(approved["pinyin"])
        ok, _ = master.validate_pinyin(w, py)
        if not ok:
            invalid_words.add(w)
            continue
        sources = list(rec.get("sources") or [])
        days_seen = int(rec.get("days_seen", 1))
        tier = str(approved.get("tier") or "trend")
        p_useful = float(approved.get("p_useful") or 0.72)
        try:
            last_d = dt.date.fromisoformat(str(rec.get("last_seen", today_iso))[:10])
            age_days = max(0, (today - last_d).days)
        except ValueError:
            age_days = 0
        raw_w = calibrate_hotword_weight(
            p_useful=p_useful,
            tier=tier,
            days_seen=days_seen,
            source_count=len(sources),
            age_days=age_days,
            tag=str(approved.get("reason") or ""),
        )
        wt = master.safe_weight(py, raw_w)
        rows.append((w, py, wt))
        # For widespread colloquial dual readings (e.g. 哪吒 ne zha / na zha), emit a slightly
        # lower-weight colloquial alias so both standard and colloquial typists match cleanly.
        if "哪吒" in w:
            alt_py = py.replace("ne zha", "na zha") if "ne zha" in py else py.replace("na zha", "ne zha")
            if alt_py != py and master.validate_pinyin(w, alt_py)[0] and not master.has_pair(w, alt_py):
                rows.append((w, alt_py, master.safe_weight(alt_py, max(50, int(raw_w * 0.75)))))
        rec["admitted"] = True
        seen_words.add(w)

    rows.sort(key=lambda r: (-r[2], len(r[0]), r[0]))
    overflow_words = {r[0] for r in rows[max_entries:]}
    rows = rows[:max_entries]
    emitted_words = {r[0] for r in rows}
    # Evict invalid entries and rows cut off by max_entries, while keeping unadmitted
    # re-soaking entries in pool so they can accumulate sightings across runs.
    for w in (overflow_words - emitted_words) | invalid_words:
        pool.pop(w, None)
    return rows


def assemble_active_en_rows(
    en_pool: dict[str, dict[str, Any]],
    en_cache: llm.JudgmentCache,
    en_in_master: Any,
    today: dt.date,
    *,
    existing_codes: set[str] | None = None,
    allow_bootstrap: bool = False,
    max_entries: int = MAX_EN_HOTWORDS,
) -> list[tuple[str, str, int]]:
    """Assemble active EN mixed-input hotword rows from pool + approved cache and bound overflow."""
    today_iso = today.isoformat()
    active_existing = existing_codes or set()
    en_rows: list[tuple[str, str, int]] = []
    seen_en_codes: set[str] = set()
    invalid_codes: set[str] = set()

    for code, rec in en_pool.items():
        if en_in_master(code) or code in seen_en_codes:
            continue
        approved = en_cache.is_cached_approved(code)
        if approved is None:
            continue
        if not is_en_admitted(
            rec,
            allow_bootstrap=allow_bootstrap,
            already_active=code in active_existing,
        ):
            continue
        canonical = str(approved.get("pinyin") or "").strip()
        if not llm._PURE_EN_RE.fullmatch(canonical) or canonical.lower() != code:
            invalid_codes.add(code)
            continue
        sources = list(rec.get("sources") or [])
        days_seen = int(rec.get("days_seen", 1))
        tier = str(approved.get("tier") or "trend")
        p_useful = float(approved.get("p_useful") or 0.72)
        try:
            last_d = dt.date.fromisoformat(str(rec.get("last_seen", today_iso))[:10])
            age_days = max(0, (today - last_d).days)
        except ValueError:
            age_days = 0
        raw_w = calibrate_hotword_weight(
            p_useful=p_useful,
            tier=tier,
            days_seen=days_seen,
            source_count=len(sources),
            age_days=age_days,
            tag=str(approved.get("reason") or ""),
        )
        # Keep English hotwords calibrated below permanent modern tech terms (4217) in songyan_en.
        wt = min(3800, max(100, int(round(raw_w * 0.75))))
        en_rows.append((canonical, code, wt))
        rec["admitted"] = True
        seen_en_codes.add(code)

    en_rows.sort(key=lambda r: (-r[2], len(r[1]), r[1]))
    overflow_codes = {r[1] for r in en_rows[max_entries:]}
    en_rows = en_rows[:max_entries]
    emitted_codes = {r[1] for r in en_rows}
    for code in (overflow_codes - emitted_codes) | invalid_codes:
        en_pool.pop(code, None)
    return en_rows


def load_en_master_codes(path: Path = DEFAULT_EN_MASTER_DICT) -> set[str]:
    """Load all existing lowercase codes from schema/dicts/songyan_en.dict.yaml for strict dedup."""
    codes: set[str] = set()
    if not path.is_file():
        return codes
    in_body = False
    for line in path.read_text(encoding="utf-8").splitlines():
        if not in_body:
            if line.strip() == "...":
                in_body = True
            continue
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        parts = s.split("\t")
        if parts[0]:
            codes.add(parts[0].strip().lower())
        if len(parts) >= 2 and parts[1]:
            codes.add(parts[1].strip().lower())
    return codes


def _existing_dict_version_if_body_same(path: Path, body_lines: list[str]) -> str | None:
    """Return the existing file's YAML version string if its non-comment body matches body_lines exactly."""
    if not path.is_file():
        return None
    in_body = False
    existing_version: str | None = None
    existing_body: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not in_body:
            stripped = line.strip()
            if stripped.startswith("version:"):
                raw_v = stripped.split(":", 1)[1].strip().strip('"').strip("'")
                if raw_v:
                    existing_version = raw_v
            elif stripped == "...":
                in_body = True
            continue
        s = line.strip()
        if s and not s.startswith("#"):
            existing_body.append(s)
    if existing_body == body_lines and existing_version:
        return existing_version
    return None


def _render_hotwords_dict(rows: list[tuple[str, str, int]], version_date: str) -> str:
    header = [
        "# Rime dictionary",
        "# encoding: utf-8",
        "# Songyan Pinyin community hotwords lexicon (GPL-3.0-only).",
        "# Generated from clean-room public trending sources, deduplicated against",
        "# songyan_base + songyan_extend, and audited for quality, safety, and readings.",
        "---",
        "name: dicts/songyan_hotwords",
        f'version: "{version_date}"',
        "sort: by_weight",
        "use_preset_vocabulary: false",
        "...",
        "",
    ]
    body = [f"{w}\t{py}\t{wt}" for w, py, wt in rows]
    return "\n".join(header + body) + "\n"


def _render_en_hotwords_dict(rows: list[tuple[str, str, int]], version_date: str) -> str:
    header = [
        "# Rime dictionary",
        "# encoding: utf-8",
        "# Songyan Pinyin English mixed-input community hotwords lexicon (GPL-3.0-only).",
        "# Generated from clean-room public trending sources, deduplicated against",
        "# dicts/songyan_en, and audited for quality, safety, and canonical casing.",
        "---",
        "name: dicts/songyan_en_hotwords",
        f'version: "{version_date}"',
        "sort: by_weight",
        "use_preset_vocabulary: false",
        "...",
        "",
    ]
    body = [f"{disp}\t{code}\t{wt}" for disp, code, wt in rows]
    return "\n".join(header + body) + "\n"


def _verify_no_core_hijacks(
    rows: list[tuple[str, str, int]], master: hp.MasterLexiconIndex
) -> None:
    for w, py, wt in rows:
        for guard_word, guard_py in CORE_COLLISION_GUARD:
            if py == guard_py and w != guard_word:
                existing = master.top_by_pinyin.get(guard_py)
                if existing and wt >= existing[1]:
                    raise RuntimeError(
                        f"Collision guard failed: hotword {w!r} ({py}, w={wt}) >= master {existing}"
                    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Build and sign Songyan Pinyin hotwords dictionary.")
    parser.add_argument("--keygen", action="store_true", help="Generate hybrid ML-DSA-65 + Ed25519 keypairs and exit.")
    parser.add_argument("--sign-dir", type=Path, help="Sign an existing unsigned release directory and exit.")
    parser.add_argument("--verify-dir", type=Path, help="Verify an existing release directory and exit.")
    parser.add_argument("--mldsa65-public-key-b64", "--public-key-b64", dest="mldsa65_public_key_b64", type=str, default="", help="Base64 1952-byte ML-DSA-65 public key.")
    parser.add_argument("--ed25519-public-key-b64", type=str, default="", help="Base64 32-byte Ed25519 public key.")
    parser.add_argument("--master-lexicon", type=Path, help="Path to v4_lexicon_standard.json[.gz]")
    parser.add_argument("--master-zip", type=Path, help="Path to songyan-pinyin.zip release archive")
    parser.add_argument("--master-dicts-dir", type=Path, help="Path to directory with songyan_{base,extend}.dict.yaml")
    parser.add_argument("--wiki-days", type=int, default=5, help="Days of Chinese Wikipedia pageviews to aggregate.")
    parser.add_argument("--save-fetch", type=Path, help="Save fetched bundle JSON for reproducible A/B runs.")
    parser.add_argument("--load-fetch", type=Path, help="Load a previously saved fetch bundle JSON instead of HTTP.")
    parser.add_argument("--use-llm", action="store_true", help="Run multi-round LLM extraction & audit.")
    parser.add_argument("--no-llm", action="store_true", help="Skip LLM calls (local dry-run / heuristic preview).")
    parser.add_argument("--dry-run", action="store_true", help="Do not overwrite schema/dicts/songyan_hotwords.dict.yaml.")
    parser.add_argument("--allow-bootstrap", action="store_true", help="Bypass circuit breaker during initial bootstrap.")
    parser.add_argument("--dict-out", type=Path, default=DEFAULT_DICT_OUT)
    parser.add_argument("--pool-path", type=Path, default=DEFAULT_POOL_PATH)
    parser.add_argument("--cache-path", type=Path, default=DEFAULT_CACHE_PATH)
    parser.add_argument("--en-dict-out", type=Path, default=DEFAULT_EN_DICT_OUT)
    parser.add_argument("--en-pool-path", type=Path, default=DEFAULT_EN_POOL_PATH)
    parser.add_argument("--en-cache-path", type=Path, default=DEFAULT_EN_CACHE_PATH)
    parser.add_argument("--en-master-dict", type=Path, default=DEFAULT_EN_MASTER_DICT)
    parser.add_argument("--release-dir", type=Path, default=DEFAULT_RELEASE_DIR)
    parser.add_argument("--signing-key-env", type=str, default="HOTWORDS_MLDSA65_PRIVATE_SEED")
    parser.add_argument("--signing-key-file", type=Path, help="Optional file containing base64 32-byte ML-DSA-65 seed.")
    parser.add_argument("--ed25519-key-env", type=str, default="HOTWORDS_ED25519_PRIVATE_KEY")
    parser.add_argument("--ed25519-key-file", type=Path, help="Optional file containing base64 32-byte Ed25519 private key.")
    args = parser.parse_args()

    if args.keygen:
        pqc_seed_b64, pqc_pub_b64 = _generate_mldsa65_keypair()
        ed_priv_b64, ed_pub_b64 = _generate_ed25519_keypair()
        print("=== SECRETS (store ONLY in GitHub Repository Secrets) ===")
        print("HOTWORDS_MLDSA65_PRIVATE_SEED=" + pqc_seed_b64)
        print("HOTWORDS_ED25519_PRIVATE_KEY=" + ed_priv_b64)
        print("\n=== PUBLIC KEYS (store in Repository Variables & embed in Android/iOS) ===")
        print("HOTWORDS_MLDSA65_PUBLIC_KEY=" + pqc_pub_b64)
        print("HOTWORDS_ED25519_PUBLIC_KEY=" + ed_pub_b64)
        return 0

    if args.sign_dir:
        pqc_seed_b64, ed_priv_b64 = _resolve_signing_keys(args)
        m = sign_release_dir(
            args.sign_dir,
            mldsa65_private_seed_b64=pqc_seed_b64 or None,
            ed25519_private_key_b64=ed_priv_b64 or None,
        )
        print(
            f"[SIGN OK] dir={args.sign_dir} entries={m['entry_count']} "
            f"sig_algs={m.get('sig_algs', [])}"
        )
        return 0

    if args.verify_dir:
        m = verify_signed_release(
            args.verify_dir,
            mldsa65_public_key_b64=args.mldsa65_public_key_b64 or None,
            ed25519_public_key_b64=args.ed25519_public_key_b64 or None,
        )
        en_info = (
            f" en_entries={m['en_entry_count']} en_gz_bytes={m['en_gz_size_bytes']}"
            if m.get("en_file")
            else ""
        )
        print(
            f"[VERIFY OK] entries={m['entry_count']}{en_info} updated_at={m['updated_at']} "
            f"gz_bytes={m['gz_size_bytes']} sig_algs={m.get('sig_algs', [])}"
        )
        return 0

    now_utc = dt.datetime.now(dt.timezone.utc)
    today_iso = now_utc.date().isoformat()
    now_ts = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")

    print("[1/6] Loading Songyan Pinyin master lexicon...")
    master = _load_master(args)
    en_master_codes = load_en_master_codes(args.en_master_dict)
    print(
        f"      Master lexicon: {len(master.words):,} unique zh words, "
        f"{len(master.char_readings):,} chars | {len(en_master_codes):,} en codes"
    )

    if args.load_fetch and args.load_fetch.is_file():
        print(f"[2/6] Loading saved fetch bundle from {args.load_fetch}...")
        raw_b = json.loads(args.load_fetch.read_text(encoding="utf-8"))
        bundle = src.FetchBundle(
            fetched_at=raw_b["fetched_at"],
            entities=[src.RawEntity(**e) for e in raw_b.get("entities") or []],
            titles=[src.RawTitle(**t) for t in raw_b.get("titles") or []],
            reports=[src.SourceReport(**r) for r in raw_b.get("reports") or []],
        )
        print(f"      Loaded entities={len(bundle.entities)} titles={len(bundle.titles)}")
    else:
        wiki_days = args.wiki_days if args.allow_bootstrap else min(args.wiki_days, 2)
        wiki_months = 12 if args.allow_bootstrap else 0
        bili_weekly = 52 if args.allow_bootstrap else 1
        print(
            f"[2/6] Fetching public trending sources "
            f"(wiki_days={wiki_days}, wiki_months={wiki_months}, bilibili_weekly={bili_weekly})..."
        )
        bundle = src.fetch_all_sources(
            wiki_days=wiki_days,
            wiki_months=wiki_months,
            bilibili_weekly_limit=bili_weekly,
        )
        ok_sources = sum(1 for r in bundle.reports if r.ok)
        print(f"      Sources OK: {ok_sources}/{len(bundle.reports)} | entities={len(bundle.entities)} titles={len(bundle.titles)}")
        if ok_sources < 5:
            print("ERROR: Too few sources succeeded (<5); aborting to protect dictionary.", file=sys.stderr)
            return 2
        if args.save_fetch:
            args.save_fetch.parent.mkdir(parents=True, exist_ok=True)
            args.save_fetch.write_text(
                json.dumps(
                    {
                        "fetched_at": bundle.fetched_at,
                        "entities": [vars(e) for e in bundle.entities],
                        "titles": [vars(t) for t in bundle.titles],
                        "reports": [vars(r) for r in bundle.reports],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

    # Prepare LLM clients if requested
    use_llm = args.use_llm and not args.no_llm
    if not use_llm and not args.dry_run:
        print("ERROR: --no-llm is preview-only and requires --dry-run (never publish unaudited terms).", file=sys.stderr)
        return 2
    primary_client: llm.OpenAICompatClient | None = None
    reviewer_client: llm.OpenAICompatClient | None = None
    arbiter_client: llm.OpenAICompatClient | None = None
    if use_llm:
        p_cfg = llm.LLMConfig.from_env("HOTWORDS_PRIMARY", "primary")
        if p_cfg is None:
            print(
                "ERROR: --use-llm requires HOTWORDS_PRIMARY_BASE_URL, HOTWORDS_PRIMARY_API_KEY, "
                "and HOTWORDS_PRIMARY_MODEL.",
                file=sys.stderr,
            )
            return 2
        primary_client = llm.OpenAICompatClient(p_cfg)
        r_cfg = llm.LLMConfig.from_env("HOTWORDS_REVIEWER", "reviewer", fallback_prefix="HOTWORDS_PRIMARY")
        reviewer_client = llm.OpenAICompatClient(r_cfg) if r_cfg else None
        a_cfg = llm.LLMConfig.from_env("HOTWORDS_ARBITER", "arbiter", fallback_prefix="HOTWORDS_PRIMARY")
        arbiter_client = llm.OpenAICompatClient(a_cfg) if a_cfg else None

    # Update rolling lifecycle pools (zh + en)
    print("[3/6] Updating lifecycle pools and deduplicating against master lexicons...")
    pool = _load_pool(args.pool_path)
    cache = llm.JudgmentCache(args.cache_path)
    en_pool = _load_pool(args.en_pool_path)
    en_cache = llm.JudgmentCache(args.en_cache_path)

    def _en_in_master(code: str) -> bool:
        return code in en_master_codes or not llm._PURE_EN_RE.fullmatch(code)

    def _touch_en_pool(
        code: str,
        display: str,
        source_names: set[str],
        category: str,
        score: float,
    ) -> None:
        code = code.strip().lower()
        display = display.strip()
        if not llm._PURE_EN_RE.fullmatch(code) or display.lower() != code or code in en_master_codes:
            en_pool.pop(code, None)
            return
        rec = en_pool.get(code)
        if rec is None:
            en_pool[code] = {
                "display": display,
                "first_seen": today_iso,
                "last_seen": today_iso,
                "days_seen": 1,
                "sources": sorted(source_names),
                "category": category,
                "max_score": score,
                "admitted": False,
            }
        else:
            if rec.get("last_seen") != today_iso:
                rec["days_seen"] = int(rec.get("days_seen", 1)) + 1
                rec["last_seen"] = today_iso
            prev_disp = str(rec.get("display") or code)
            if prev_disp.islower() and not display.islower():
                rec["display"] = display
            rec["sources"] = sorted(set(rec.get("sources") or []) | source_names)
            rec["max_score"] = max(float(rec.get("max_score", 0.0)), score)

    def _touch_pool(
        word: str,
        source_names: set[str],
        category: str,
        mainland: bool,
        structured: bool,
        score: float,
    ) -> None:
        if master.has_word(word) or src.is_deterministic_noise(word):
            pool.pop(word, None)
            return
        rec = pool.get(word)
        if rec is None:
            pool[word] = {
                "first_seen": today_iso,
                "last_seen": today_iso,
                "days_seen": 1,
                "sources": sorted(source_names),
                "category": category,
                "mainland": mainland,
                "structured": structured,
                "max_score": score,
                "admitted": False,
            }
        else:
            if rec.get("last_seen") != today_iso:
                rec["days_seen"] = int(rec.get("days_seen", 1)) + 1
                rec["last_seen"] = today_iso
            rec["sources"] = sorted(set(rec.get("sources") or []) | source_names)
            rec["mainland"] = bool(rec.get("mainland")) or mainland
            rec["structured"] = bool(rec.get("structured")) or structured
            rec["max_score"] = max(float(rec.get("max_score", 0.0)), score)

    for e in bundle.entities:
        _touch_pool(
            word=e.term,
            source_names={e.source},
            category=e.category,
            mainland=e.mainland,
            structured=True,
            score=e.score,
        )

    # Round 0: Extract CJK + English mixed-input terms from realtime titles (only when LLM is enabled)
    if primary_client is not None and bundle.titles:
        print(f"      Extracting zh + en terms from {len(bundle.titles)} realtime titles...")
        extracted, extracted_en = llm.extract_terms_and_en_from_titles(
            primary_client, [(t.title, t.source) for t in bundle.titles]
        )
        for word, srcs in extracted.items():
            _touch_pool(
                word=word,
                source_names=srcs,
                category="realtime",
                mainland=True,
                structured=False,
                score=60.0,
            )
        for code, (display, srcs) in extracted_en.items():
            _touch_en_pool(
                code=code,
                display=display,
                source_names=srcs,
                category="realtime_en",
                score=60.0,
            )

    # Prune expired soaking entries, aged-out active entries (capped smoothly per run),
    # rejected entries, and master-merged entries
    prev_count = _count_existing_dict_entries(args.dict_out)
    existing_zh_words = _load_existing_dict_keys(args.dict_out, col=0)
    aged_cap = None if args.allow_bootstrap or prev_count < 30 else max(10, int(prev_count * 0.15))
    prune_stats = prune_pool(pool, cache, master.has_word, now_utc.date(), max_aged_out=aged_cap)
    print(
        f"      ZH pool pruned: soak_expired={prune_stats['soak_expired']}, "
        f"aged_out={prune_stats['aged_out']}, rejected_evicted={prune_stats['rejected_evicted']}, "
        f"master_merged={prune_stats['master_merged']} | remaining={len(pool)}"
    )
    en_prev_count = _count_existing_dict_entries(args.en_dict_out)
    existing_en_codes = _load_existing_dict_keys(args.en_dict_out, col=1, lower=True)
    en_aged_cap = None if args.allow_bootstrap or en_prev_count < 20 else max(5, int(en_prev_count * 0.15))
    en_prune_stats = prune_pool(en_pool, en_cache, _en_in_master, now_utc.date(), max_aged_out=en_aged_cap)
    print(
        f"      EN pool pruned: soak_expired={en_prune_stats['soak_expired']}, "
        f"aged_out={en_prune_stats['aged_out']}, rejected_evicted={en_prune_stats['rejected_evicted']}, "
        f"master_merged={en_prune_stats['master_merged']} | remaining={len(en_pool)}"
    )

    # Admission gate: select terms eligible for auditing
    eligible_for_audit: list[llm.CandidateMeta] = []
    for w, rec in pool.items():
        if cache.is_cached_approved(w) is not None or cache.is_cached_rejected(w, now_utc.date()):
            continue
        if not is_zh_admitted(rec, allow_bootstrap=args.allow_bootstrap):
            continue
        plan = master.plan_pinyin(w)
        if plan is None:
            continue
        eligible_for_audit.append(
            llm.CandidateMeta(
                word=w,
                sources=list(rec.get("sources") or []),
                mainland=bool(rec.get("mainland")),
                category=str(rec.get("category") or "other"),
                plan=plan,
            )
        )

    en_eligible_for_audit: list[llm.EnCandidateMeta] = []
    for code, rec in en_pool.items():
        if en_cache.is_cached_approved(code) is not None or en_cache.is_cached_rejected(code, now_utc.date()):
            continue
        if not is_en_admitted(rec, allow_bootstrap=args.allow_bootstrap):
            continue
        disp = str(rec.get("display") or code)
        if disp.lower() != code:
            disp = code
        en_eligible_for_audit.append(
            llm.EnCandidateMeta(
                code=code,
                display=disp,
                sources=list(rec.get("sources") or []),
                category=str(rec.get("category") or "realtime_en"),
            )
        )

    mono_cnt = sum(1 for c in eligible_for_audit if c.plan.is_monophonic)
    poly_cnt = len(eligible_for_audit) - mono_cnt
    print(
        f"[4/6] Eligible new candidates to audit: zh={len(eligible_for_audit)} "
        f"(mono={mono_cnt}, poly={poly_cnt}) | en={len(en_eligible_for_audit)}"
    )

    audit_decisions: list[llm.AuditDecision] = []
    en_audit_decisions: list[llm.AuditDecision] = []
    if primary_client is not None and eligible_for_audit:
        decisions = llm.audit_candidates_multi_round(
            candidates=eligible_for_audit,
            master=master,
            primary=primary_client,
            reviewer=reviewer_client,
            arbiter=arbiter_client,
        )
        audit_decisions = decisions
        kept = sum(1 for d in decisions if d.keep)
        print(f"      ZH LLM audit completed: kept={kept}/{len(decisions)}", flush=True)
        for d in decisions:
            cache.record(d, today_iso)
            if not d.keep:
                # Immediately evict rejected words from the active soaking pool (cache keeps 90d TTL)
                pool.pop(d.word, None)
    if primary_client is not None and en_eligible_for_audit:
        en_decisions = llm.audit_en_candidates_multi_round(
            candidates=en_eligible_for_audit,
            primary=primary_client,
            reviewer=reviewer_client,
            arbiter=arbiter_client,
        )
        en_audit_decisions = en_decisions
        en_kept = sum(1 for d in en_decisions if d.keep)
        print(f"      EN LLM audit completed: kept={en_kept}/{len(en_decisions)}", flush=True)
        for d in en_decisions:
            en_cache.record(d, today_iso)
            if not d.keep:
                en_pool.pop(d.word, None)
    if primary_client is not None and (eligible_for_audit or en_eligible_for_audit):
        for label, cli in (
            ("primary", primary_client),
            ("reviewer", reviewer_client),
            ("arbiter", arbiter_client),
        ):
            if cli is not None and cli.usage.calls > 0:
                u = cli.usage
                print(
                    f"      Token usage [{label}]: calls={u.calls} "
                    f"in={u.prompt_tokens:,} (cached={u.cached_tokens:,}) "
                    f"out={u.completion_tokens:,} (reasoning={u.reasoning_tokens:,})",
                    flush=True,
                )
    elif not use_llm:
        print("      (--no-llm mode: skipping LLM calls; building preview from cached + monophonic mainland entities)")

    # Assemble active hotwords rows
    print("[5/6] Calibrating weights and verifying collision guards...")
    rows = assemble_active_zh_rows(
        pool=pool,
        cache=cache,
        master=master,
        today=now_utc.date(),
        existing_words=existing_zh_words,
        allow_bootstrap=args.allow_bootstrap,
        max_entries=MAX_HOTWORDS,
    )

    # 2) In --no-llm preview mode only, include deterministic monophonic mainland entities so local
    #    packaging / librime / signing can be exercised end-to-end without spending API credits.
    if not use_llm:
        seen_words = {r[0] for r in rows}
        for c in eligible_for_audit:
            if c.word in seen_words or not (c.mainland and c.plan.is_monophonic and c.plan.auto_pinyin):
                continue
            wt = master.safe_weight(c.plan.auto_pinyin, TIER_BASE_WEIGHTS["trend"])
            rows.append((c.word, c.plan.auto_pinyin, wt))
            seen_words.add(c.word)
        rows.sort(key=lambda r: (-r[2], len(r[0]), r[0]))
        rows = rows[:MAX_HOTWORDS]
    _verify_no_core_hijacks(rows, master)

    # Assemble active English mixed-input hotwords rows
    en_rows = assemble_active_en_rows(
        en_pool=en_pool,
        en_cache=en_cache,
        en_in_master=_en_in_master,
        today=now_utc.date(),
        existing_codes=existing_en_codes,
        allow_bootstrap=args.allow_bootstrap,
        max_entries=MAX_EN_HOTWORDS,
    )

    # Circuit breaker against unexpected collapse
    if not args.allow_bootstrap:
        if len(rows) == 0:
            print("ERROR: Circuit breaker tripped: 0 hotwords produced. Pass --allow-bootstrap to override.", file=sys.stderr)
            return 3
        if prev_count >= 30 and len(rows) < int(prev_count * (1.0 - MAX_DROP_RATIO)):
            print(
                f"ERROR: Circuit breaker tripped: new count {len(rows)} dropped >{int(MAX_DROP_RATIO*100)}% "
                f"from existing {prev_count}. Pass --allow-bootstrap to override.",
                file=sys.stderr,
            )
            return 3
        if en_prev_count >= 20 and len(en_rows) < int(en_prev_count * (1.0 - MAX_DROP_RATIO)):
            print(
                f"ERROR: Circuit breaker tripped: new en count {len(en_rows)} dropped >{int(MAX_DROP_RATIO*100)}% "
                f"from existing {en_prev_count}. Pass --allow-bootstrap to override.",
                file=sys.stderr,
            )
            return 3

    zh_body_lines = [f"{w}\t{py}\t{wt}" for w, py, wt in rows]
    zh_version = _existing_dict_version_if_body_same(args.dict_out, zh_body_lines) or today_iso
    dict_text = _render_hotwords_dict(rows, zh_version)
    dict_bytes = dict_text.encode("utf-8")
    gz_bytes = _deterministic_gzip(dict_bytes)

    en_body_lines = [f"{disp}\t{code}\t{wt}" for disp, code, wt in en_rows]
    en_version = _existing_dict_version_if_body_same(args.en_dict_out, en_body_lines) or today_iso
    en_dict_text = _render_en_hotwords_dict(en_rows, en_version)
    en_dict_bytes = en_dict_text.encode("utf-8")
    en_gz_bytes = _deterministic_gzip(en_dict_bytes)

    manifest: dict[str, Any] = {
        "schema_version": 1,
        "id": "songyan_hotwords",
        "file": "songyan_hotwords.dict.yaml.gz",
        "updated_at": now_ts,
        "entry_count": len(rows),
        "dict_sha256": _sha256_bytes(dict_bytes),
        "gz_sha256": _sha256_bytes(gz_bytes),
        "gz_size_bytes": len(gz_bytes),
        "en_file": "songyan_en_hotwords.dict.yaml.gz",
        "en_entry_count": len(en_rows),
        "en_dict_sha256": _sha256_bytes(en_dict_bytes),
        "en_gz_sha256": _sha256_bytes(en_gz_bytes),
        "en_gz_size_bytes": len(en_gz_bytes),
        "min_scheme_version": "1.0.0",
    }

    # Optional hybrid PQC (ML-DSA-65) + Ed25519 signatures over the exact same canonical payload
    pqc_seed_b64, ed_priv_b64 = _resolve_signing_keys(args)

    sig_algs: list[str] = []
    if pqc_seed_b64:
        sig_algs.append("ML-DSA-65")
    if ed_priv_b64:
        sig_algs.append("Ed25519")
    if sig_algs:
        manifest["sig_algs"] = sig_algs
        canonical = _canonical_manifest_payload(manifest)
        if pqc_seed_b64:
            manifest["mldsa65_sig"] = _sign_mldsa65(canonical, pqc_seed_b64)
        if ed_priv_b64:
            manifest["ed25519_sig"] = _sign_ed25519(canonical, ed_priv_b64)

    print(
        f"[6/6] Built songyan_hotwords: zh_entries={len(rows)} (raw={len(dict_bytes):,} B, gz={len(gz_bytes):,} B) | "
        f"en_entries={len(en_rows)} (raw={len(en_dict_bytes):,} B, gz={len(en_gz_bytes):,} B) | "
        f"sig_algs={manifest.get('sig_algs', [])}"
    )

    # Always write release preview artifacts to --release-dir
    args.release_dir.mkdir(parents=True, exist_ok=True)
    (args.release_dir / "songyan_hotwords.dict.yaml").write_bytes(dict_bytes)
    (args.release_dir / "songyan_hotwords.dict.yaml.gz").write_bytes(gz_bytes)
    (args.release_dir / "songyan_en_hotwords.dict.yaml").write_bytes(en_dict_bytes)
    (args.release_dir / "songyan_en_hotwords.dict.yaml.gz").write_bytes(en_gz_bytes)
    (args.release_dir / "hotwords-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    if audit_decisions or en_audit_decisions:
        report_payload = {
            "updated_at": now_ts,
            "approved": [
                {
                    "word": d.word,
                    "pinyin": d.pinyin,
                    "tier": d.tier,
                    "zone": d.zone,
                    "p_useful": d.p_useful,
                    "p_valid": d.p_valid,
                    "p_ad": d.p_ad,
                    "p_risk": d.p_risk,
                    "reason": d.reason,
                }
                for d in audit_decisions
                if d.keep
            ],
            "rejected": [
                {
                    "word": d.word,
                    "zone": d.zone,
                    "p_useful": d.p_useful,
                    "p_valid": d.p_valid,
                    "p_ad": d.p_ad,
                    "p_risk": d.p_risk,
                    "reason": d.reason,
                }
                for d in audit_decisions
                if not d.keep
            ],
            "en_approved": [
                {
                    "code": d.word,
                    "display": d.pinyin,
                    "tier": d.tier,
                    "zone": d.zone,
                    "p_useful": d.p_useful,
                    "p_valid": d.p_valid,
                    "p_ad": d.p_ad,
                    "p_risk": d.p_risk,
                    "reason": d.reason,
                }
                for d in en_audit_decisions
                if d.keep
            ],
            "en_rejected": [
                {
                    "code": d.word,
                    "zone": d.zone,
                    "p_useful": d.p_useful,
                    "p_valid": d.p_valid,
                    "p_ad": d.p_ad,
                    "p_risk": d.p_risk,
                    "reason": d.reason,
                }
                for d in en_audit_decisions
                if not d.keep
            ],
        }
        (args.release_dir / "audit_report.json").write_text(
            json.dumps(report_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    if not args.dry_run:
        pruned_app, pruned_rej = cache.prune(
            now_utc.date(), set(pool.keys()), master.has_word, approved_dormant_ttl_days=90
        )
        en_pruned_app, en_pruned_rej = en_cache.prune(
            now_utc.date(), set(en_pool.keys()), _en_in_master, approved_dormant_ttl_days=90
        )
        if pruned_app or pruned_rej or en_pruned_app or en_pruned_rej:
            print(
                f"      Cache pruned: zh(dormant={pruned_app}, rej={pruned_rej}) | "
                f"en(dormant={en_pruned_app}, rej={en_pruned_rej})"
            )
        args.dict_out.parent.mkdir(parents=True, exist_ok=True)
        args.dict_out.write_bytes(dict_bytes)
        _save_pool(args.pool_path, pool, now_ts)
        cache.save()
        args.en_dict_out.parent.mkdir(parents=True, exist_ok=True)
        args.en_dict_out.write_bytes(en_dict_bytes)
        _save_pool(args.en_pool_path, en_pool, now_ts)
        en_cache.save()
        print(
            f"      Updated {args.dict_out}, {args.en_dict_out}, "
            f"{args.pool_path}, {args.cache_path}, {args.en_pool_path}, and {args.en_cache_path}"
        )
    else:
        print(f"      Dry-run complete. Inspect preview artifacts in {args.release_dir}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
