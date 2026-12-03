"""
Clean-Room Modular Songyan Pinyin Rime Package Compiler (GPL-3.0-only).

Assembles a complete, self-contained, Android/iOS/Desktop-ready `songyan-pinyin` Rime package
from a calibrated lexicon JSON and the static schema sources under `schema/`:

  - Copies all 4 core input method schemas (`songyan_pinyin`, `songyan_flypy`,
    `songyan_double_pinyin`, `songyan_mspy`), plus `songyan_en.schema.yaml` dependency,
    `songyan_base.yaml`, `songyan_algebra.yaml`, `songyan_symbols.yaml`,
    `songyan_app_settings.yaml`, `default.yaml`, `manifest.yaml`,
    `songyan_pinyin.dict.yaml`, `songyan_en.dict.yaml`, `dicts/songyan_en.dict.yaml`,
    `lua/songyan_date.lua`, and `opencc/songyan_emoji.{json,txt}`.
  - Exports calibrated modular Chinese dictionaries (`W = clamp(c * f^alpha, 1, w_max)`):
      - `dicts/songyan_chars.dict.yaml`   (1-char entries)
      - `dicts/songyan_words.dict.yaml`   (2-4 char words & entities)
      - `dicts/songyan_phrases.dict.yaml` (5+ char phrases)
  - Preserves the commented `dicts/songyan_yue` slot in `songyan_pinyin.dict.yaml` for future
    toggleable Cantonese expansion.

Usage:
  python3 builder/compile_rime_dict.py \
      --lexicon path/to/lexicon.json \
      --out-dir dist/songyan-pinyin \
      --alpha 1.35 --w-max 10000000 \
      --edge-penalty -8.0 --no-model-edge-penalty -5.0
"""
from __future__ import annotations

import argparse
import gzip
import json
import re
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SCHEMA_DIR = ROOT / "schema"


def _write_dict_table(path: Path, name: str, version: str, rows: list[tuple[tuple[str, str], int]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    header = [
        "# Rime dictionary",
        "# encoding: utf-8",
        "# Clean-room Songyan Pinyin modular lexicon (GPL-3.0-only).",
        "---",
        f"name: {name}",
        f'version: "{version}"',
        "sort: by_weight",
        "use_preset_vocabulary: false",
        "...",
        "",
    ]
    body = [f"{w}\t{py}\t{W}" for (w, py), W in rows]
    path.write_text("\n".join(header + body) + "\n", encoding="utf-8")


def _copy_schema_tree(schema_dir: Path, out_dir: Path) -> None:
    if not schema_dir.is_dir():
        raise FileNotFoundError(f"Schema directory not found: {schema_dir}")
    for src in sorted(schema_dir.rglob("*")):
        if src.is_dir() or src.name.startswith("."):
            continue
        rel = src.relative_to(schema_dir)
        dst = out_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)


def _patch_app_settings_penalties(
    settings_path: Path,
    edge_penalty: float,
    no_model_edge_penalty: float,
) -> None:
    text = settings_path.read_text(encoding="utf-8")
    text = re.sub(
        r"(?m)^(\s*edge_penalty:\s*)[-\d.]+",
        rf"\g<1>{edge_penalty}",
        text,
    )
    text = re.sub(
        r"(?m)^(\s*no_model_edge_penalty:\s*)[-\d.]+",
        rf"\g<1>{no_model_edge_penalty}",
        text,
    )
    settings_path.write_text(text, encoding="utf-8")


def write_rime_files(
    lex: dict,
    out_dir: Path,
    alpha: float = 1.35,
    w_max: float = 10_000_000.0,
    edge_penalty: float = -8.0,
    no_model_edge_penalty: float = -5.0,
    version: str = "2026-12-03",
    schema_dir: Path = DEFAULT_SCHEMA_DIR,
) -> dict[str, int]:
    out_dir.mkdir(parents=True, exist_ok=True)
    _copy_schema_tree(schema_dir, out_dir)
    _patch_app_settings_penalties(
        out_dir / "songyan_app_settings.yaml",
        edge_penalty=edge_penalty,
        no_model_edge_penalty=no_model_edge_penalty,
    )

    entries = lex["entries"]
    max_f = max(e[2] for e in entries)
    c_scale = w_max / (max_f ** alpha)

    # Deduplicate (word, py) keeping max calibrated integer weight
    best: dict[tuple[str, str], int] = {}
    for w, py, raw_f, _layer in entries:
        W = max(1, min(int(round(w_max)), int(round(c_scale * (raw_f ** alpha)))))
        k = (w, py)
        if k not in best or W > best[k]:
            best[k] = W

    chars_rows: list[tuple[tuple[str, str], int]] = []
    words_rows: list[tuple[tuple[str, str], int]] = []
    phrases_rows: list[tuple[tuple[str, str], int]] = []

    for item in sorted(best.items(), key=lambda kv: (len(kv[0][0]), -kv[1], kv[0][0], kv[0][1])):
        wlen = len(item[0][0])
        if wlen == 1:
            chars_rows.append(item)
        elif wlen <= 4:
            words_rows.append(item)
        else:
            phrases_rows.append(item)

    dicts_dir = out_dir / "dicts"
    _write_dict_table(dicts_dir / "songyan_chars.dict.yaml", "dicts/songyan_chars", version, chars_rows)
    _write_dict_table(dicts_dir / "songyan_words.dict.yaml", "dicts/songyan_words", version, words_rows)
    _write_dict_table(dicts_dir / "songyan_phrases.dict.yaml", "dicts/songyan_phrases", version, phrases_rows)

    counts = {
        "chars": len(chars_rows),
        "words": len(words_rows),
        "phrases": len(phrases_rows),
        "total": len(best),
    }
    print(
        f"[compile_rime] Wrote {counts['total']:,} modular entries "
        f"(chars={counts['chars']:,}, words={counts['words']:,}, phrases={counts['phrases']:,}) "
        f"+ 4 schemas -> {out_dir}",
        flush=True,
    )
    return counts


def _load_lexicon(path: Path) -> dict:
    if path.suffix == ".gz":
        with gzip.open(path, "rt", encoding="utf-8") as f:
            return json.load(f)
    return json.loads(path.read_text(encoding="utf-8"))


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--lexicon", type=Path, required=True)
    p.add_argument("--out-dir", type=Path, required=True)
    p.add_argument("--schema-dir", type=Path, default=DEFAULT_SCHEMA_DIR)
    p.add_argument("--alpha", type=float, default=1.35)
    p.add_argument("--w-max", type=float, default=10_000_000.0)
    p.add_argument("--edge-penalty", type=float, default=-8.0)
    p.add_argument("--no-model-edge-penalty", type=float, default=-5.0)
    p.add_argument("--version", type=str, default="2026-12-03")
    args = p.parse_args()

    lex = _load_lexicon(args.lexicon)
    write_rime_files(
        lex=lex,
        out_dir=args.out_dir,
        alpha=args.alpha,
        w_max=args.w_max,
        edge_penalty=args.edge_penalty,
        no_model_edge_penalty=args.no_model_edge_penalty,
        version=args.version,
        schema_dir=args.schema_dir,
    )


if __name__ == "__main__":
    main()
