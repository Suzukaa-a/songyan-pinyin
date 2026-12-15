"""
Songyan Pinyin Release Packager (GPL-3.0-only).

Compiles and packages a single self-contained, deterministic ZIP archive (`songyan-pinyin.zip`)
ready for Songyan Android, Songyan iOS, and Desktop Rime, with a two-tier dictionary layout
(both enabled by default):

  - `dicts/songyan_base.dict.yaml`   : core lexicon (~1.36M entries)
  - `dicts/songyan_extend.dict.yaml` : extended lexicon (~931K entries = full - base;
                                       comment out `- dicts/songyan_extend` on low-RAM devices)

The archive includes:
  - `default.yaml` (enables ONLY `songyan_pinyin` by default -> single-prism first deploy)
  - `manifest.yaml` (Contract v1 metadata declaring all 4 schemas: `songyan_pinyin`,
    `songyan_flypy`, `songyan_double_pinyin`, `songyan_mspy`)
  - Dictionaries (`dicts/songyan_{base,extend,en}.dict.yaml`), `songyan_app_settings.yaml`,
    `lua/songyan_date.lua`, `opencc/songyan_emoji.{json,txt}`, `LICENSE` (GPL-3.0-only), and `NOTICE`.
  - Exact `SHA256SUMS.txt` and `release_manifest.json` written to `--out-dir`.

Usage:
  python3 builder/package_songyan_scheme.py \
      --lexicon .local/v4_lexicon_standard.json \
      --base-lexicon .local/v4_lexicon_lite.json \
      --out-dir dist
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import re
import shutil
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOCAL = ROOT / ".local"
SCRATCH = ROOT / ".scratch"
DEFAULT_SCHEMA_DIR = ROOT / "schema"
DEFAULT_FULL_LEXICON = LOCAL / "v4_lexicon_standard.json"
DEFAULT_BASE_LEXICON = LOCAL / "v4_lexicon_lite.json"
DEFAULT_OUT_DIR = LOCAL / "release_preview"

# Mirrors Android/iOS RecipeResourceBudget limits
MAX_SOURCE_FILE_BYTES = 128 * 1024 * 1024
MAX_SOURCE_TOTAL_BYTES = 256 * 1024 * 1024
MAX_FILE_COUNT = 2000
DETERMINISTIC_ZIP_TIME = (2026, 12, 3, 0, 0, 0)

sys.path.insert(0, str(Path(__file__).resolve().parent))
import compile_rime_dict as compiler  # noqa: E402


def _trash(path: Path) -> None:
    if not path.exists():
        return
    trash_dir = Path.home() / ".Trash"
    if trash_dir.is_dir():
        dst = trash_dir / f"{path.name}_{int(time.time())}_{os.getpid()}"
        shutil.move(str(path), str(dst))
    elif path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink()


def _load_lexicon(path: Path) -> dict:
    if path.suffix == ".gz":
        with gzip.open(path, "rt", encoding="utf-8") as f:
            return json.load(f)
    return json.loads(path.read_text(encoding="utf-8"))


def _count_dict_entries(dict_path: Path) -> int:
    in_body = False
    n = 0
    with dict_path.open("r", encoding="utf-8") as f:
        for line in f:
            if not in_body:
                if line.strip() == "...":
                    in_body = True
                continue
            s = line.strip()
            if s and not s.startswith("#"):
                n += 1
    return n


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _annotate_manifest_version(manifest_path: Path, version: str) -> None:
    txt = manifest_path.read_text(encoding="utf-8")
    txt = re.sub(r"(?m)^version:\s*.*$", f"version: {version}", txt)
    manifest_path.write_text(txt, encoding="utf-8")


def _validate_stage_tree(stage_dir: Path) -> tuple[list[Path], int]:
    files = sorted(p for p in stage_dir.rglob("*") if p.is_file() and not p.name.startswith("."))
    if len(files) > MAX_FILE_COUNT:
        raise ValueError(f"Package exceeds max file count ({len(files)} > {MAX_FILE_COUNT})")

    total_bytes = 0
    for f in files:
        rel = f.relative_to(stage_dir).as_posix()
        if rel.startswith("/") or ".." in rel.split("/") or "\\" in rel:
            raise ValueError(f"Unsafe archive path: {rel}")
        sz = f.stat().st_size
        if sz > MAX_SOURCE_FILE_BYTES:
            raise ValueError(f"File exceeds 128 MiB limit: {rel} ({sz} bytes)")
        total_bytes += sz
    if total_bytes > MAX_SOURCE_TOTAL_BYTES:
        raise ValueError(f"Package exceeds 256 MiB total limit ({total_bytes} bytes)")

    # Verify default.yaml advertises all 4 canonical schemas
    default_txt = (stage_dir / "default.yaml").read_text(encoding="utf-8")
    listed = re.findall(r"(?m)^\s*-\s*schema:\s*(\S+)\s*$", default_txt)
    expected = ["songyan_pinyin", "songyan_flypy", "songyan_double_pinyin", "songyan_mspy"]
    if listed != expected:
        raise ValueError(f"default.yaml schema_list check failed: got={listed}, expected={expected}")

    for required in (
        "manifest.yaml",
        "LICENSE",
        "NOTICE",
        "songyan_pinyin.schema.yaml",
        "songyan_jyutping.schema.yaml",
        "songyan_jyutping.dict.yaml",
        "songyan_app_settings.yaml",
        "songyan_pinyin_yue.dict.yaml",
        "dicts/songyan_base.dict.yaml",
        "dicts/songyan_extend.dict.yaml",
        "dicts/songyan_hotwords.dict.yaml",
        "dicts/songyan_en_hotwords.dict.yaml",
        "dicts/songyan_yue.dict.yaml",
        "dicts/songyan_jyutping_chars.dict.yaml",
        "lua/songyan_csw.lua",
        "lua/songyan_csw_words.lua",
    ):
        if not (stage_dir / required).is_file():
            raise FileNotFoundError(f"Missing required release file: {required}")

    return files, total_bytes


def build_release_zip(
    lex: dict | None,
    zip_path: Path,
    base_lex: dict | None = None,
    alpha: float = 1.35,
    w_max: float = 10_000_000.0,
    edge_penalty: float = -8.0,
    no_model_edge_penalty: float = -5.0,
    version: str = "1.0.0",
    dict_version: str = "2026-12-03",
    schema_dir: Path = DEFAULT_SCHEMA_DIR,
    stage_parent: Path | None = None,
    prebuilt_dicts_dir: Path | None = None,
) -> dict:
    """Compile two-tier package + LICENSE/NOTICE into a deterministic release ZIP and return metadata."""
    stage_root = stage_parent or (SCRATCH / f"pkg_stage_{os.getpid()}")
    stage_dir = stage_root / "stage_songyan_pinyin"
    _trash(stage_dir)
    stage_dir.mkdir(parents=True, exist_ok=True)

    try:
        if prebuilt_dicts_dir is not None:
            compiler._copy_schema_tree(schema_dir, stage_dir)
            compiler._patch_app_settings_penalties(
                stage_dir / "songyan_app_settings.yaml",
                edge_penalty=edge_penalty,
                no_model_edge_penalty=no_model_edge_penalty,
            )
            dst_dicts = stage_dir / "dicts"
            dst_dicts.mkdir(parents=True, exist_ok=True)
            counts: dict[str, int] = {}
            for key, fn in (
                ("base", "songyan_base.dict.yaml"),
                ("extend", "songyan_extend.dict.yaml"),
            ):
                src = prebuilt_dicts_dir / fn
                if not src.is_file():
                    raise FileNotFoundError(f"Missing prebuilt dict file: {src}")
                shutil.copy2(src, dst_dicts / fn)
                counts[key] = _count_dict_entries(src)
            counts["total"] = counts["base"] + counts["extend"]
        else:
            if lex is None:
                raise ValueError("Either lex or prebuilt_dicts_dir must be provided")
            counts = compiler.write_rime_files(
                lex=lex,
                out_dir=stage_dir,
                alpha=alpha,
                w_max=w_max,
                edge_penalty=edge_penalty,
                no_model_edge_penalty=no_model_edge_penalty,
                version=dict_version,
                schema_dir=schema_dir,
                base_lex=base_lex,
            )
        for doc_name in ("LICENSE", "NOTICE"):
            src_doc = ROOT / doc_name
            if not src_doc.is_file():
                raise FileNotFoundError(f"Missing repo root {doc_name}: {src_doc}")
            shutil.copy2(src_doc, stage_dir / doc_name)

        _annotate_manifest_version(stage_dir / "manifest.yaml", version=version)
        files, total_uncompressed = _validate_stage_tree(stage_dir)

        zip_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_zip = zip_path.with_suffix(".zip.tmp")
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
            for f in files:
                rel = f.relative_to(stage_dir).as_posix()
                zi = zipfile.ZipInfo(filename=rel, date_time=DETERMINISTIC_ZIP_TIME)
                zi.compress_type = zipfile.ZIP_DEFLATED
                zi.external_attr = 0o644 << 16
                zf.writestr(zi, f.read_bytes())
        tmp_zip.replace(zip_path)

        sha256 = _sha256_file(zip_path)
        zip_bytes = zip_path.stat().st_size
        return {
            "filename": zip_path.name,
            "path": str(zip_path),
            "sha256": sha256,
            "zip_bytes": zip_bytes,
            "uncompressed_bytes": total_uncompressed,
            "file_count": len(files),
            "entries": counts,
            "calibration": {
                "alpha": alpha,
                "w_max": int(w_max),
                "edge_penalty": edge_penalty,
                "no_model_edge_penalty": no_model_edge_penalty,
                "max_homophones": 8,
            },
            "version": version,
            "dict_version": dict_version,
        }
    finally:
        if stage_parent is None:
            _trash(stage_root)
        else:
            _trash(stage_dir)


def main() -> None:
    p = argparse.ArgumentParser(description="Package Songyan Pinyin release ZIP (base + extend dictionaries).")
    p.add_argument("--lexicon", type=Path, default=DEFAULT_FULL_LEXICON, help="Full lexicon JSON (.json or .json.gz)")
    p.add_argument("--base-lexicon", type=Path, default=DEFAULT_BASE_LEXICON, help="Base lexicon subset JSON; full minus base goes into dicts/songyan_extend.dict.yaml")
    p.add_argument("--prebuilt-dicts", type=Path, default=None, help="Directory with prebuilt songyan_base.dict.yaml and songyan_extend.dict.yaml")
    p.add_argument("--schema-dir", type=Path, default=DEFAULT_SCHEMA_DIR)
    p.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    p.add_argument("--alpha", type=float, default=1.35)
    p.add_argument("--w-max", type=float, default=10_000_000.0)
    p.add_argument("--edge-penalty", type=float, default=-8.0)
    p.add_argument("--no-model-edge-penalty", type=float, default=-5.0)
    p.add_argument("--version", type=str, default="1.0.0")
    p.add_argument("--dict-version", type=str, default="2026-12-03")
    args = p.parse_args()

    args.out_dir.mkdir(parents=True, exist_ok=True)
    zip_path = args.out_dir / "songyan-pinyin.zip"

    t0 = time.time()
    if args.prebuilt_dicts is not None:
        lex = None
        base_lex = None
        source_label = str(args.prebuilt_dicts)
    else:
        if not args.lexicon.is_file():
            raise FileNotFoundError(f"Full lexicon JSON not found: {args.lexicon}")
        if not args.base_lexicon.is_file():
            raise FileNotFoundError(f"Base lexicon JSON not found: {args.base_lexicon}")
        lex = _load_lexicon(args.lexicon)
        base_lex = _load_lexicon(args.base_lexicon)
        source_label = f"{args.lexicon.name} (base={args.base_lexicon.name})"

    meta = build_release_zip(
        lex=lex,
        base_lex=base_lex,
        zip_path=zip_path,
        alpha=args.alpha,
        w_max=args.w_max,
        edge_penalty=args.edge_penalty,
        no_model_edge_penalty=args.no_model_edge_penalty,
        version=args.version,
        dict_version=args.dict_version,
        schema_dir=args.schema_dir,
        prebuilt_dicts_dir=args.prebuilt_dicts,
    )
    meta["source_lexicon"] = source_label
    print(
        f"[package] {meta['filename']}: {meta['entries']['total']:,} entries "
        f"(base={meta['entries']['base']:,}, extend={meta['entries']['extend']:,}) | "
        f"zip={meta['zip_bytes']/1e6:.2f} MB (raw={meta['uncompressed_bytes']/1e6:.2f} MB, "
        f"{meta['file_count']} files) | sha256={meta['sha256'][:16]}... ({time.time()-t0:.1f}s)",
        flush=True,
    )

    (args.out_dir / "SHA256SUMS.txt").write_text(f"{meta['sha256']}  {meta['filename']}\n", encoding="utf-8")
    (args.out_dir / "release_manifest.json").write_text(
        json.dumps({"artifacts": [meta]}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"[package] Wrote SHA256SUMS.txt & release_manifest.json -> {args.out_dir}", flush=True)


if __name__ == "__main__":
    main()
