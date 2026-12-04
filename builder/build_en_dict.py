"""
Build `schema/dicts/songyan_en.dict.yaml` from Google AOSP LatinIME's Apache-2.0
English wordlist (`aosp_en_wordlist.combined.gz`) plus a small curated modern
tech/brand supplement (Apache-2.0 / Songyan Contributors).

Design goals:
  1. 100% permissive data (Apache-2.0) — zero GPL/CC-BY-SA dictionary sources.
  2. Powers BOTH:
       - Chinese+English mixed input (`table_translator@songyan_en` inside
         `songyan_pinyin` / double-pinyin schemas)
       - Standalone ABC English word suggestions on Songyan Android & iOS
         (`songyan_en.schema.yaml`).
  3. Exponential frequency un-logging (`10 ** (f / 40.0)`) so Rime's linear
     frequency table ranks everyday English completions accurately (`th` ->
     `the`, `this`, `that`; `hel` -> `hello`, `help`).
  4. Deduplicates noisy ALL-CAPS variants (`INTERNET` vs `internet`) and drops
     possessive `'s` bloat (`band's`, `city's`) while keeping true English
     contractions (`don't`, `can't`, `I'm`, `you're`) plus safe no-apostrophe
     aliases (`dont` -> `don't`, `cant` -> `can't`) that never collide with
     normal words (`were`, `ill`, `its`, `id`).

Usage:
  python3 builder/build_en_dict.py
"""
from __future__ import annotations

import argparse
import gzip
import math
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_AOSP_GZ = ROOT / ".local/sources/aosp_en_wordlist.combined.gz"
DEFAULT_OUT = ROOT / "schema/dicts/songyan_en.dict.yaml"

SKIP_FLAGS = {"offensive", "nonword", "babytalk", "drugs"}
PURE_ALPHA_RE = re.compile(r"^[A-Za-z]+$")
CONTRACTION_RE = re.compile(r"^[A-Za-z]+'[A-Za-z]+$")

# Real English contractions to retain (and optionally alias without apostrophe).
KEEP_CONTRACTIONS = {
    "don't", "can't", "won't", "didn't", "doesn't", "isn't", "aren't",
    "wasn't", "weren't", "hasn't", "haven't", "hadn't", "couldn't",
    "wouldn't", "shouldn't", "mustn't", "needn't", "ain't",
    "i'm", "i'll", "i've", "i'd",
    "you're", "you'll", "you've", "you'd",
    "he's", "he'll", "he'd",
    "she's", "she'll", "she'd",
    "it's", "it'll", "it'd",
    "we're", "we'll", "we've", "we'd",
    "they're", "they'll", "they've", "they'd",
    "that's", "that'll", "that'd",
    "what's", "what'll", "what're", "what've",
    "who's", "who'll", "who're", "who've", "who'd",
    "where's", "where'd", "when's", "why's", "how's", "how'd",
    "there's", "there'll", "there're", "there'd",
    "here's", "let's", "y'all", "ma'am", "o'clock",
}

# Contractions whose no-apostrophe form is overwhelmingly intended on mobile
# keyboards even if an obscure homograph exists (`cant`, `wont`, `lets`).
FORCE_NO_APOSTROPHE_ALIAS = {
    "don't", "can't", "won't", "didn't", "doesn't", "isn't", "aren't",
    "wasn't", "weren't", "haven't", "hasn't", "hadn't", "wouldn't",
    "couldn't", "shouldn't", "you're", "they're", "that's", "what's",
    "there's", "here's", "where's", "who's", "how's", "let's", "i've",
    "you've", "we've", "they've", "you'll", "they'll",
}

# Universally used 2-letter ALL-CAPS abbreviations worth keeping; other 2-letter
# ALL-CAPS tokens (mostly US postal codes like MA/DE/LA/CA/PA) pollute pinyin.
KEEP_2LETTER_UPPER = {
    "OK", "US", "UK", "EU", "UN", "TV", "PC", "AI", "UI", "UX", "OS", "IP",
    "ID", "IT", "HR", "PR", "QA", "PM", "VR", "AR", "ML", "DL", "DB", "IO",
    "CD", "HD", "FM", "AM", "AD", "BC", "IQ", "EQ", "DJ", "MV", "VS", "GG",
    "CV", "PS", "QR",
}

# Curated modern tech, product, and developer vocabulary (Apache-2.0 / Songyan).
# Tuple: (display_word, effective_aosp_freq, override_primary_casing)
MODERN_SUPPLEMENT: list[tuple[str, int, bool]] = [
    # Core mobile / AI / OS brands (proper casing preferred)
    ("Android", 155, True),
    ("iPhone", 155, True),
    ("iPad", 145, True),
    ("iOS", 155, True),
    ("macOS", 150, True),
    ("MacBook", 145, True),
    ("AirPods", 135, True),
    ("WatchOS", 110, True),
    ("visionOS", 110, True),
    ("Google", 155, True),
    ("GitHub", 155, True),
    ("GitLab", 130, True),
    ("ChatGPT", 155, True),
    ("OpenAI", 145, True),
    ("DeepSeek", 145, True),
    ("Claude", 145, True),
    ("Gemini", 145, True),
    ("Anthropic", 130, True),
    ("Qwen", 140, True),
    ("Llama", 130, True),
    ("Copilot", 130, True),
    ("Cursor", 130, False),
    ("Antigravity", 125, True),
    ("Songyan", 145, True),
    ("Rime", 140, True),
    ("OpenCC", 125, True),
    ("WiFi", 155, True),
    ("Bluetooth", 135, True),
    ("YouTube", 150, True),
    ("TikTok", 145, True),
    ("WeChat", 150, True),
    ("Alipay", 145, True),
    ("Bilibili", 145, True),
    ("Taobao", 135, True),
    ("Douyin", 135, True),
    ("Xiaohongshu", 125, True),
    ("Zhihu", 130, True),
    ("Telegram", 140, True),
    ("WhatsApp", 145, True),
    ("Instagram", 145, True),
    ("Facebook", 140, True),
    ("Twitter", 140, True),
    ("Reddit", 135, True),
    ("LinkedIn", 135, True),
    ("Spotify", 140, True),
    ("Netflix", 140, True),
    ("Discord", 140, True),
    ("Figma", 135, True),
    ("Notion", 135, False),
    ("Obsidian", 125, False),
    ("Linear", 120, False),
    ("Vercel", 125, True),
    ("Cloudflare", 130, True),
    ("Supabase", 120, True),
    ("Firebase", 130, True),
    ("NVIDIA", 145, True),
    ("AMD", 140, True),
    ("Intel", 140, True),
    ("Qualcomm", 130, True),
    ("Snapdragon", 130, True),
    ("Tesla", 140, True),
    ("SpaceX", 135, True),
    ("Microsoft", 145, True),
    ("Windows", 150, True),
    ("Linux", 150, True),
    ("Ubuntu", 140, True),
    ("Debian", 130, True),
    ("ArchLinux", 115, True),
    ("Homebrew", 125, True),
    ("Chrome", 145, True),
    ("Firefox", 140, True),
    ("Safari", 140, True),
    ("VSCode", 145, True),
    ("Xcode", 140, True),
    ("JetBrains", 125, True),
    ("IntelliJ", 125, True),
    ("Gradle", 135, True),
    ("CMake", 135, True),
    ("Bazel", 120, True),
    ("Docker", 145, True),
    ("Kubernetes", 140, True),
    ("Nginx", 135, True),
    ("Redis", 135, True),
    ("MySQL", 140, True),
    ("PostgreSQL", 135, True),
    ("SQLite", 135, True),
    ("MongoDB", 130, True),
    ("PyTorch", 140, True),
    ("TensorFlow", 135, True),
    ("vLLM", 130, True),
    ("ONNX", 130, True),
    ("CUDA", 135, True),
    ("LoRA", 130, True),
    ("Markdown", 135, True),
    # Programming languages & frameworks
    ("Python", 155, True),
    ("JavaScript", 150, True),
    ("TypeScript", 150, True),
    ("Kotlin", 145, True),
    ("SwiftUI", 140, True),
    ("Golang", 135, True),
    ("Java", 145, True),
    ("Rust", 140, False),
    ("Swift", 140, False),
    ("Flutter", 135, False),
    ("React", 140, False),
    ("Vue", 135, True),
    ("NextJS", 125, True),
    ("NodeJS", 130, True),
    ("Svelte", 120, True),
    ("Tailwind", 125, True),
    ("GraphQL", 130, True),
    ("gRPC", 130, True),
    ("WebAssembly", 125, True),
    ("WASM", 125, True),
    # Acronyms & developer essentials
    ("AI", 160, True),
    ("API", 155, True),
    ("App", 155, True),
    ("APK", 145, True),
    ("IPA", 140, True),
    ("ABI", 130, True),
    ("ADB", 135, True),
    ("AWS", 145, True),
    ("GCP", 135, True),
    ("CLI", 145, True),
    ("CPU", 150, True),
    ("GPU", 150, True),
    ("NPU", 135, True),
    ("TPU", 130, True),
    ("RAM", 145, True),
    ("ROM", 140, True),
    ("SSD", 145, True),
    ("HDD", 135, True),
    ("USB", 150, True),
    ("HDMI", 140, True),
    ("NFC", 140, True),
    ("GPS", 145, True),
    ("VPN", 145, True),
    ("DNS", 140, True),
    ("SSH", 145, True),
    ("SSL", 140, True),
    ("TLS", 135, True),
    ("TCP", 140, True),
    ("UDP", 135, True),
    ("HTTP", 150, True),
    ("HTTPS", 150, True),
    ("URL", 150, True),
    ("URI", 130, True),
    ("HTML", 145, True),
    ("CSS", 145, True),
    ("JSON", 150, True),
    ("YAML", 145, True),
    ("TOML", 130, True),
    ("XML", 140, True),
    ("CSV", 140, True),
    ("SQL", 150, True),
    ("SDK", 150, True),
    ("JDK", 135, True),
    ("NDK", 135, True),
    ("JNI", 130, True),
    ("IME", 140, True),
    ("LLM", 150, True),
    ("MCP", 135, True),
    ("RAG", 135, True),
    ("OAuth", 135, True),
    ("JWT", 135, True),
    ("UUID", 135, True),
    ("UTF", 135, True),
    ("ASCII", 135, True),
    ("PDF", 150, True),
    ("PPT", 150, True),
    ("Excel", 145, True),
    ("GIF", 145, True),
    ("PNG", 145, True),
    ("JPG", 145, True),
    ("JPEG", 140, True),
    ("SVG", 140, True),
    ("WebP", 130, True),
    ("MP3", 140, True),
    ("MP4", 145, True),
    ("ZIP", 145, True),
    ("FPS", 145, True),
    ("KPI", 140, True),
    ("OKR", 140, True),
    ("ROI", 135, True),
    ("QPS", 135, True),
    ("SLA", 130, True),
    ("OOM", 135, True),
    ("SaaS", 135, True),
    ("PaaS", 125, True),
    ("Git", 150, True),
    ("Lua", 135, True),
    ("UI", 155, True),
    ("UX", 150, True),
    ("OS", 150, True),
    ("PC", 150, True),
    ("ID", 150, True),
    ("IP", 150, True),
    ("OK", 160, True),
    ("hello", 165, False),
    ("thanks", 165, False),
    ("please", 165, False),
    ("sorry", 160, False),
    ("emoji", 140, False),
    ("pinyin", 140, False),
    ("async", 135, False),
    ("await", 135, False),
    ("rebase", 135, False),
    ("hotfix", 135, False),
    ("dogfood", 125, False),
    ("todo", 140, False),
    ("wip", 130, False),
    ("enum", 130, False),
    ("struct", 135, False),
    ("params", 135, False),
    ("utils", 135, False),
    ("config", 145, False),
    ("repo", 140, False),
    ("webhook", 130, False),
    ("chatbot", 130, False),
    ("podcast", 135, False),
    ("screenshot", 135, False),
    ("selfie", 130, False),
    ("livestream", 125, False),
    ("vlog", 135, False),
    ("blog", 140, False),
]


def aosp_freq_to_weight(f: int) -> int:
    """Convert AOSP logarithmic frequency (1..222) back to linear Rime weight."""
    return max(1, int(round(10.0 ** (f / 40.0))))


def build_entries(aosp_gz: Path, min_freq: int = 45) -> list[tuple[str, str, int]]:
    text = gzip.decompress(aosp_gz.read_bytes()).decode("utf-8")

    # Best AOSP record per lowercase key: code -> (display_word, freq)
    best: dict[str, tuple[str, int]] = {}
    for line in text.splitlines()[1:]:
        s = line.strip()
        if not s.startswith("word="):
            continue
        parts: dict[str, str] = {}
        for item in s.split(","):
            if "=" in item:
                k, v = item.split("=", 1)
                parts[k] = v
        word = parts.get("word", "")
        if not word:
            continue
        flags = parts.get("flags", "")
        if flags in SKIP_FLAGS:
            continue
        f = int(parts.get("f", "0") or 0)
        if f < min_freq:
            continue

        lo = word.lower()
        if PURE_ALPHA_RE.match(word):
            # Drop noisy 2-letter ALL-CAPS US state codes, keep real acronyms.
            if len(word) == 2 and word.isupper() and word not in KEEP_2LETTER_UPPER:
                continue
            # Drop obscure 3-letter ALL-CAPS radio/org codes (WOR, SYS, THC, THQ, PEO).
            if len(word) == 3 and word.isupper() and f < 115:
                continue
            # Keep single-letter 'a' and 'I' only.
            if len(word) == 1 and word not in {"a", "I"}:
                continue
        elif CONTRACTION_RE.match(word):
            if lo not in KEEP_CONTRACTIONS:
                continue
        else:
            continue

        prev = best.get(lo)
        if prev is None:
            best[lo] = (word, f)
        else:
            prev_word, prev_f = prev
            # Prefer higher frequency; on ties prefer non-ALL-CAPS.
            if f > prev_f or (f == prev_f and prev_word.isupper() and not word.isupper()):
                best[lo] = (word, f)

    # Merge curated modern tech & brand terms.
    # For proper-cased brands that also exist as lowercase words (e.g. "app",
    # "android", "python", "google"), store proper-cased primary AND keep a
    # secondary lowercase variant if needed only for lowercase everyday words.
    extra_variants: list[tuple[str, str, int]] = []
    for display, eff_f, override_case in MODERN_SUPPLEMENT:
        lo = display.lower()
        if not PURE_ALPHA_RE.match(lo):
            continue
        prev = best.get(lo)
        if prev is None:
            best[lo] = (display, eff_f)
        else:
            prev_word, prev_f = prev
            if override_case:
                best[lo] = (display, max(prev_f, eff_f))
            else:
                best[lo] = (prev_word, max(prev_f, eff_f))

    # Add no-apostrophe aliases for contractions (e.g. `dont` -> `don't`,
    # `cant` -> `can't`) when unambiguous or overwhelmingly preferred on mobile.
    for lo, (word, f) in list(best.items()):
        if "'" not in lo:
            continue
        stripped = lo.replace("'", "")
        if not stripped or not PURE_ALPHA_RE.match(stripped):
            continue
        if stripped not in best or lo in FORCE_NO_APOSTROPHE_ALIAS:
            extra_variants.append((word, stripped, aosp_freq_to_weight(max(1, f - 2))))

    rows: list[tuple[str, str, int]] = []
    seen: set[tuple[str, str]] = set()
    for code, (word, f) in best.items():
        w = aosp_freq_to_weight(f)
        key = (word, code)
        if key not in seen:
            seen.add(key)
            rows.append((word, code, w))
    for word, code, w in extra_variants:
        key = (word, code)
        if key not in seen:
            seen.add(key)
            rows.append((word, code, w))

    # Sort deterministically by descending weight, then code, then display word.
    rows.sort(key=lambda r: (-r[2], r[1], r[0]))
    return rows


def write_dict(rows: list[tuple[str, str, int]], out_path: Path) -> None:
    lines = [
        "# Rime dictionary",
        "# encoding: utf-8",
        "# Songyan English lexicon (Apache-2.0 data).",
        "# Generated from Google AOSP LatinIME dictionaries/en_wordlist.combined.gz (Apache-2.0)",
        "# plus Songyan modern technical vocabulary supplement (Apache-2.0).",
        "# Regenerate via: python3 builder/build_en_dict.py",
        "---",
        "name: dicts/songyan_en",
        'version: "2026-12-04"',
        "sort: by_weight",
        "use_preset_vocabulary: false",
        "...",
        "",
    ]
    for word, code, weight in rows:
        lines.append(f"{word}\t{code}\t{weight}")
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--aosp-gz", type=Path, default=DEFAULT_AOSP_GZ)
    p.add_argument("--out", type=Path, default=DEFAULT_OUT)
    p.add_argument("--min-freq", type=int, default=45)
    args = p.parse_args()

    rows = build_entries(args.aosp_gz, min_freq=args.min_freq)
    write_dict(rows, args.out)
    print(f"Wrote {len(rows)} entries to {args.out} ({args.out.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()
