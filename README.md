# songyan-pinyin

[![License: GPL-3.0-only](https://img.shields.io/badge/License-GPL--3.0--only-blue.svg)](LICENSE)

[中文](README.zh-CN.md)

Clean-room modern Simplified Chinese Pinyin Rime schema and lexicon for [Songyan IME](https://github.com/Suzukaa-a/songyan-android) ([iOS](https://github.com/Suzukaa-a/songyan-ios)) and desktop Rime (`librime`).

- **Language & grammar models**: [github.com/Suzukaa-a/songyan-lm](https://github.com/Suzukaa-a/songyan-lm) · [huggingface.co/Suzukaa-a/songyan-lm](https://huggingface.co/Suzukaa-a/songyan-lm)
- **Prebuilt release packages**: [GitHub Releases](https://github.com/Suzukaa-a/songyan-pinyin/releases/latest)

## Features

- **4 built-in input methods** sharing one modular dictionary and user dictionary (`user_dict: songyan_pinyin`):
  - `songyan_pinyin` — Full Pinyin (enabled by default for fast single-prism mobile deployment)
  - `songyan_flypy` — Xiaohe Double Pinyin (小鹤双拼)
  - `songyan_double_pinyin` — Ziranma Double Pinyin (自然码双拼)
  - `songyan_mspy` — Microsoft Double Pinyin (微软双拼)
- **Clean-room permissive lexicon**: compiled exclusively from Unicode Unihan, THUOCL, and verified-permissive corpora (see [DATA_SOURCES.lock](DATA_SOURCES.lock) and [NOTICE](NOTICE)). Zero third-party Rime dictionaries are copied.
- **Single package, two-tier dictionary** (`songyan-pinyin.zip`, ~2.29M entries total, ~24 MB ZIP), both enabled by default in `songyan_pinyin.dict.yaml`:
  - `dicts/songyan_base.dict.yaml` — core lexicon (~1.36M entries)
  - `dicts/songyan_extend.dict.yaml` — extended lexicon (~931K entries); on low-RAM devices, comment out `- dicts/songyan_extend` in `songyan_pinyin.dict.yaml` and redeploy to reduce memory usage
- **Built-in conveniences**:
  - 11 independently toggleable fuzzy pinyin pairs (applied before full-pinyin and double-pinyin algebra)
  - OpenCC script conversion (`简体` / `繁體` / `臺灣` / `香港`)
  - Clean-room English mixed input (`songyan_en`)
  - Toggleable Emoji candidates (OpenCC)
  - Punctuation presets (`“”` / `「」`) and quick symbol menus (`/fh`, `/bd`, `/jt`, `/sx`, `/dw`, `/sz`, `/lm`, `/xl`, `/xing`, `/bq`)
  - Sandbox-safe Lua quick triggers (`rq`/`date`, `sj`/`time`, `xq`/`week`, `dt`, `ts`, `rmb<amount>`)
- **Non-destructive customization**: app settings live in `songyan_app_settings.yaml`; user-authored `<schema_id>.custom.yaml` files are never overwritten and always take precedence.

## Installation

### Songyan IME (Android / iOS)

Download the latest `songyan-pinyin.zip` from [GitHub Releases](https://github.com/Suzukaa-a/songyan-pinyin/releases/latest) (or install directly from Songyan IME settings) and import it.

### Desktop Rime (Squirrel / Weasel / Fcitx5-Rime / IBus-Rime)

1. Download `songyan-pinyin.zip` from [GitHub Releases](https://github.com/Suzukaa-a/songyan-pinyin/releases/latest).
2. Extract its contents into your Rime user data directory.
3. Optional: to reduce memory on low-RAM devices, comment out `- dicts/songyan_extend` in `songyan_pinyin.dict.yaml`.
4. Optional: to enable double-pinyin schemas alongside full pinyin, add them to `default.custom.yaml`:
   ```yaml
   patch:
     schema_list:
       - schema: songyan_pinyin
       - schema: songyan_flypy
       - schema: songyan_double_pinyin
       - schema: songyan_mspy
   ```
5. Redeploy Rime.

## Repository Layout

- `schema/` — Rime schemas, algebra presets, symbols, English mixed-input dictionary, Lua quick triggers, and OpenCC emoji table
- `builder/` — clean-room lexicon compiler (`compile_rime_dict.py`), source verifier (`verify_data_sources.py`), and deterministic ZIP release packager (`package_songyan_scheme.py`)
- `tests/` — real-`librime` integration test suite (`test_schema_librime.py`)
- `DATA_SOURCES.lock` & `NOTICE` — provenance lockfile and third-party data attributions

## Testing & Packaging

Run the real-`librime` feature and hygiene test suite (requires `librime` + `librime-lua` + OpenCC data):

```bash
python3 tests/test_schema_librime.py --fast
```

Build a deterministic release ZIP from compiled lexicon JSON (`.json` or `.json.gz`):

```bash
python3 builder/package_songyan_scheme.py \
  --lexicon path/to/v4_lexicon_standard.json.gz \
  --base-lexicon path/to/v4_lexicon_lite.json.gz \
  --version 1.0.0 \
  --out-dir dist
```

## License

This repository is licensed under the GNU General Public License v3.0 only (`GPL-3.0-only`). See [LICENSE](LICENSE) and [NOTICE](NOTICE).
