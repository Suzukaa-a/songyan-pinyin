<div align="center">

# songyan-pinyin

**RIME input methods for Pinyin, Double Pinyin and Jyutping, with built-in dictionaries and community hotwords.**

[![CI](https://github.com/Suzukaa-a/songyan-pinyin/actions/workflows/ci.yml/badge.svg)](https://github.com/Suzukaa-a/songyan-pinyin/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/Suzukaa-a/songyan-pinyin)](https://github.com/Suzukaa-a/songyan-pinyin/releases/latest)
[![License](https://img.shields.io/badge/license-GPL--3.0-blue)](LICENSE)

English · [简体中文](README.zh-CN.md)

<br>

<img src=".github/screenshots/demo.png" width="820" alt="Songyan Pinyin live demo — hotwords, niche terms, and whole-sentence reranking">

</div>

Built for [Songyan for Android](https://github.com/Suzukaa-a/songyan-android), [Songyan for iOS](https://github.com/Suzukaa-a/songyan-ios), and desktop RIME (`librime`).

- **Prebuilt release packages:** [GitHub Releases](https://github.com/Suzukaa-a/songyan-pinyin/releases/latest)
- **Language & grammar models:** [github.com/Suzukaa-a/songyan-lm](https://github.com/Suzukaa-a/songyan-lm) · [huggingface.co/Suzukaa-a/songyan-lm](https://huggingface.co/Suzukaa-a/songyan-lm)

## Features

- **Five built-in input methods**. Full Pinyin and the three Double Pinyin layouts share a dictionary and learned entries. Jyutping keeps its own.
  - `songyan_pinyin` — Full Pinyin
  - `songyan_flypy` — Xiaohe Double Pinyin (小鹤双拼)
  - `songyan_double_pinyin` — Ziranma Double Pinyin (自然码双拼)
  - `songyan_mspy` — Microsoft Double Pinyin (微软双拼)
  - `songyan_jyutping` — Cantonese Jyutping (松烟粤拼). Type `jamcaa` for 飲茶 without tone numbers.
- **Open-source two-tier lexicon** (`songyan-pinyin.zip`, ~2.29M entries total, ~24 MB ZIP), compiled from Unicode Unihan, THUOCL, and public corpora (see [DATA_SOURCES.lock](DATA_SOURCES.lock) and [NOTICE](NOTICE)):
  - `dicts/songyan_base.dict.yaml` — core lexicon (~1.36M entries)
  - `dicts/songyan_extend.dict.yaml` — extended lexicon (~931K entries); comment out `- dicts/songyan_extend` in `songyan_pinyin.dict.yaml` on low-RAM devices to reduce memory usage
- **Optional Cantonese lexicon (`dicts/songyan_yue.dict.yaml`):** Toggleable via `songyan_pinyin_yue.dict.yaml` (zero RAM or compile cost when off) so everyday Cantonese words and phrases can be typed directly with Full Pinyin or Double Pinyin.
- **Automated community hotwords (`dicts/songyan_hotwords.dict.yaml`):** Periodically refreshed Chinese and mixed-English trending vocabulary with soaking-pool aging, ad/spam veto, and hybrid ML-DSA-65 + Ed25519 signed releases.
- **Built-in conveniences:**
  - Google AOSP (Apache-2.0) English mixed-input lexicon (`songyan_en`)
  - OpenCC script conversion (`简体` / `繁體` / `臺灣` / `香港`)
  - Toggleable Emoji & kaomoji candidates (OpenCC)
  - 11 independently toggleable fuzzy pinyin presets in `songyan_algebra.yaml`
  - Punctuation presets (`“”` / `「」` / menu) and quick symbol menus (`/fh`, `/bd`, `/jt`, `/sx`, `/dw`, `/sz`, `/lm`, `/xl`, `/xing`, `/bq`)
  - Sandbox-safe Lua quick triggers (`rq`/`date`, `sj`/`time`, `xq`/`week`, `dt`, `ts`, `rmb<amount>`)
- **Non-destructive customization:** App UI settings write only to `songyan_app_settings.yaml`; user-authored `<schema_id>.custom.yaml` files are never overwritten and always take precedence.

## Installation

### Songyan IME (Android / iOS)

- **iOS:** Bundled with Songyan and prepared automatically on first launch.
- **Android:** One-tap install from onboarding or **Settings → Input schemes**, with in-app update suggestions when a new release is available. You can also import `songyan-pinyin.zip` manually from [GitHub Releases](https://github.com/Suzukaa-a/songyan-pinyin/releases/latest).

### Desktop RIME (Squirrel / Weasel / Fcitx5-Rime / IBus-Rime)

1. Download `songyan-pinyin.zip` from [GitHub Releases](https://github.com/Suzukaa-a/songyan-pinyin/releases/latest).
2. Extract its contents into your RIME user data directory.
3. Optional: to reduce memory on low-RAM devices, comment out `- dicts/songyan_extend` in `songyan_pinyin.dict.yaml`.
4. If you maintain a custom list of input methods in `default.custom.yaml`, keep your existing entries and add the ones you want from this list.
   ```yaml
   patch:
     schema_list:
       - schema: songyan_pinyin
       - schema: songyan_flypy
       - schema: songyan_double_pinyin
       - schema: songyan_mspy
       - schema: songyan_jyutping
   ```
5. Redeploy RIME.

## Repository Layout

- `schema/` — RIME schemas, algebra presets, symbols, Cantonese & English dictionaries, Lua quick triggers, and OpenCC emoji mappings
- `builder/` — lexicon compiler (`compile_rime_dict.py`), English/Cantonese builders (`build_en_dict.py`, `build_yue_dict.py`), community hotwords pipeline (`build_hotwords.py`, `hotwords_*.py`, `mldsa65.py`), source verifier (`verify_data_sources.py`), and deterministic ZIP packager (`package_songyan_scheme.py`)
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

## Songyan Ecosystem

| Repository | Description |
| --- | --- |
| **songyan-pinyin** (this repo) | Modern Simplified Chinese Pinyin & Double Pinyin RIME scheme, lexicon, Cantonese table & hotwords |
| [songyan-android](https://github.com/Suzukaa-a/songyan-android) | Customizable RIME keyboard for Android |
| [songyan-ios](https://github.com/Suzukaa-a/songyan-ios) | Customizable RIME keyboard for iPhone and iPad |
| [songyan-lm](https://github.com/Suzukaa-a/songyan-lm) | Typing, grammar and speech recognition models, on-device inference and the `librime` plugin |
| [songyan-asr](https://github.com/Suzukaa-a/songyan-asr) | On-device cleanup, punctuation and number formatting for Songyan dictation |
| [songyan-themes](https://github.com/Suzukaa-a/songyan-themes) | Static web appearance editor ([open online](https://suzukaa-a.github.io/songyan-themes/)) shared by Android & iOS |

## License

Copyright © 2026 Suzukaa-a. [GPL-3.0-only](LICENSE). See [NOTICE](NOTICE) for third-party data attributions.
