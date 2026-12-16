"""
Build `schema/dicts/songyan_jyutping_chars.dict.yaml` (native Hong Kong Cantonese
Jyutping dictionary for `songyan_jyutping.schema.yaml`, GPL-3.0-only).

Design goals:
  1. 100% Zero-NC strictly-permissive data:
       - Verified HK Jyutping readings from `songyan-lm`'s clean-room
         `jyutping_lexicon.tsv.gz` (Unihan `kCantonese` Unicode-3.0 + CC-BY-4.0
         verified readings; zero NC sources).
       - Secondary polyphonic readings from `Unihan.zip` `kCantonese` (Unicode-3.0).
       - Character & everyday phrase weight calibration from Songyan's strictly-permissive
         lexicon statistics (`songyan_yue.dict.yaml` + `v4_lexicon_standard.json` via
         OpenCC `s2hk.json`) so everyday HK Cantonese characters and phrases rank naturally
         even without an active `.sylm` neural model.
  2. Toneless standard LSHK Jyutping (`[a-z]+`, zero tone digits required):
       - Every syllable is strictly lowercase ASCII `[a-z]+`, matching
         `songyan_jyutping.schema.yaml`'s `speller/alphabet`.
  3. Compact & fast for mobile deployment:
       - Covers all ~29.7k verified HK Jyutping single characters (plus secondary Unihan
         polyphonic readings) and everyday HK Cantonese core phrases in <1 MiB.

Usage:
  python3 builder/build_jyutping_dict.py
"""
from __future__ import annotations

import argparse
import gzip
import json
import math
import re
import subprocess
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_JP_TSV = ROOT.parent / "songyan-lm/artifacts/v10/jyutping_lexicon.tsv.gz"
DEFAULT_UNIHAN = ROOT / ".local/sources/Unihan.zip"
DEFAULT_YUE_DICT = ROOT / "schema/dicts/songyan_yue.dict.yaml"
DEFAULT_LEXICON = ROOT / ".local/v4_lexicon_standard.json"
DEFAULT_OUT = ROOT / "schema/dicts/songyan_jyutping_chars.dict.yaml"

TONE_STRIP_RE = re.compile(r"[1-6]+$")
ALPHA_SYL_RE = re.compile(r"^[a-z]+$")

# High-frequency Cantonese-characteristic single characters that deserve strong page-1 weights.
CORE_YUE_CHARS: dict[str, int] = {
    "嘅": 95000,
    "唔": 92000,
    "係": 90000,
    "喺": 85000,
    "咗": 88000,
    "啲": 86000,
    "佢": 85000,
    "哋": 84000,
    "冇": 84000,
    "咁": 80000,
    "嘢": 82000,
    "嚟": 78000,
    "睇": 78000,
    "搵": 76000,
    "乜": 72000,
    "個": 84000,
    "嗰": 72000,
    "㗎": 68000,
    "呢": 75000,
    "點": 78000,
    "返": 78000,
    "仲": 74000,
    "畀": 74000,
    "俾": 65000,
    "諗": 68000,
    "瞓": 66000,
    "啱": 68000,
    "靚": 68000,
    "偈": 58000,
    "掂": 64000,
    "未": 76000,
    "邊": 74000,
    "一": 82000,
    "咪": 66000,
    "咩": 64000,
    "啫": 62000,
    "咋": 60000,
    "囉": 62000,
    "啩": 58000,
    "噃": 55000,
    "攰": 60000,
    "唞": 56000,
    "拎": 58000,
    "攞": 60000,
    "煲": 58000,
    "你": 95000,
    "我": 98000,
    "好": 92000,
    "人": 90000,
    "有": 90000,
    "都": 88000,
    "會": 86000,
    "去": 84000,
    "到": 84000,
    "講": 80000,
    "食": 80000,
    "飲": 74000,
    "做": 82000,
    "知": 80000,
    "想": 80000,
    "要": 82000,
    "可": 78000,
    "以": 78000,
    "多": 80000,
    "大": 80000,
    "細": 74000,
    "新": 76000,
    "香": 78000,
    "港": 78000,
    "粵": 72000,
    "語": 74000,
    "廣": 74000,
    "東": 76000,
    "話": 78000,
    "時": 80000,
    "間": 78000,
    "日": 78000,
    "今": 76000,
    "聽": 74000,
    "琴": 68000,
    "早": 74000,
    "晨": 68000,
    "晚": 72000,
    "飯": 76000,
    "工": 76000,
    "屋": 74000,
    "企": 72000,
    "謝": 74000,
    "該": 74000,
    "解": 76000,
    "問": 76000,
    "題": 76000,
    "對": 78000,
    "住": 76000,
    "開": 78000,
    "心": 78000,
}

# Everyday Hong Kong Cantonese core phrases (explicitly verified LSHK Jyutping).
CORE_JYUTPING_PHRASES: list[tuple[str, str, int]] = [
    ("你好", "nei hou", 98000),
    ("香港", "hoeng gong", 98000),
    ("香港人", "hoeng gong jan", 94000),
    ("唔該", "m goi", 96000),
    ("唔該你", "m goi nei", 88000),
    ("唔該晒", "m goi saai", 82000),
    ("多謝", "do ze", 95000),
    ("多謝你", "do ze nei", 88000),
    ("多謝晒", "do ze saai", 80000),
    ("早晨", "zou san", 92000),
    ("早唞", "zou tau", 82000),
    ("對唔住", "deoi m zyu", 90000),
    ("唔好意思", "m hou ji si", 90000),
    ("唔使客氣", "m sai haak hei", 84000),
    ("唔緊要", "m gan jiu", 84000),
    ("點解", "dim gaai", 95000),
    ("點樣", "dim joeng", 90000),
    ("點算", "dim syun", 84000),
    ("冇問題", "mou man tai", 95000),
    ("冇事", "mou si", 85000),
    ("冇所謂", "mou so wai", 84000),
    ("冇辦法", "mou baan faat", 82000),
    ("有冇", "jau mou", 88000),
    ("我哋", "ngo dei", 96000),
    ("你哋", "nei dei", 92000),
    ("佢哋", "keoi dei", 94000),
    ("唔係", "m hai", 95000),
    ("係咪", "hai mai", 92000),
    ("係呀", "hai aa", 84000),
    ("係唔係", "hai m hai", 84000),
    ("即係", "zik hai", 90000),
    ("都係", "dou hai", 90000),
    ("就係", "zau hai", 90000),
    ("真係", "zan hai", 90000),
    ("只係", "zi hai", 84000),
    ("喺度", "hai dou", 92000),
    ("喺邊度", "hai bin dou", 84000),
    ("喺屋企", "hai uk kei", 82000),
    ("喺香港", "hai hoeng gong", 82000),
    ("乜嘢", "mat je", 92000),
    ("做乜嘢", "zou mat je", 82000),
    ("做乜", "zou mat", 84000),
    ("咁樣", "gam joeng", 90000),
    ("咁多", "gam do", 84000),
    ("咁快", "gam faai", 82000),
    ("咁耐", "gam noi", 82000),
    ("呢個", "ni go", 88000),
    ("呢個", "nei go", 86000),
    ("呢啲", "ni di", 85000),
    ("呢啲", "nei di", 83000),
    ("呢度", "ni dou", 86000),
    ("呢度", "nei dou", 84000),
    ("呢", "ni", 74000),
    ("呢", "nei", 62000),
    ("幫我", "bong ngo", 86000),
    ("幫你", "bong nei", 84000),
    ("幫我睇下", "bong ngo tai haa", 84000),
    ("唔該幫我", "m goi bong ngo", 86000),
    ("做得好好", "zou dak hou hou", 84000),
    ("好犀利", "hou sai lei", 84000),
    ("冇乜嘢", "mou mat je", 84000),
    ("買個", "maai go", 84000),
    ("開個", "hoi go", 84000),
    ("飲杯", "jam bui", 84000),
    ("試下", "si haa", 86000),
    ("整返", "zing faan", 84000),
    ("嗰個", "go go", 86000),
    ("嗰啲", "go di", 84000),
    ("嗰度", "go dou", 84000),
    ("邊個", "bin go", 88000),
    ("邊度", "bin dou", 88000),
    ("而家", "ji gaa", 92000),
    ("依家", "ji gaa", 84000),
    ("聽日", "ting jat", 92000),
    ("琴日", "kam jat", 88000),
    ("今日", "gam jat", 92000),
    ("今晚", "gam maan", 92000),
    ("聽晚", "ting maan", 86000),
    ("琴晚", "kam maan", 86000),
    ("頭先", "tau sin", 84000),
    ("一陣間", "jat zan gaan", 82000),
    ("一個", "jat go", 88000),
    ("兩個", "loeng go", 84000),
    ("三個", "saam go", 82000),
    ("幾好", "gei hou", 84000),
    ("幾點", "gei dim", 86000),
    ("幾錢", "gei cin", 86000),
    ("幾多", "gei do", 86000),
    ("廣東話", "gwong dung waa", 94000),
    ("粵語", "jyut jyu", 92000),
    ("粵拼", "jyut ping", 90000),
    ("食飯", "sik faan", 92000),
    ("食咗", "sik zo", 86000),
    ("食咗飯", "sik zo faan", 88000),
    ("食咗飯未", "sik zo faan mei", 84000),
    ("食嘢", "sik je", 86000),
    ("飲茶", "jam caa", 88000),
    ("去飲茶", "heoi jam caa", 86000),
    ("去邊度", "heoi bin dou", 86000),
    ("想去", "soeng heoi", 86000),
    ("唔去", "m heoi", 84000),
    ("唔食", "m sik", 84000),
    ("仲係", "zung hai", 86000),
    ("買嘢", "maai je", 84000),
    ("做嘢", "zou je", 86000),
    ("講嘢", "gong je", 86000),
    ("講真", "gong zan", 84000),
    ("飲嘢", "jam je", 84000),
    ("返工", "faan gung", 90000),
    ("放工", "fong gung", 88000),
    ("返學", "faan hok", 86000),
    ("返嚟", "faan lai", 90000),
    ("返去", "faan heoi", 86000),
    ("返屋企", "faan uk kei", 88000),
    ("屋企", "uk kei", 92000),
    ("屋企人", "uk kei jan", 86000),
    ("睇戲", "tai hei", 88000),
    ("睇書", "tai syu", 84000),
    ("睇下", "tai haa", 86000),
    ("睇到", "tai dou", 84000),
    ("睇唔到", "tai m dou", 84000),
    ("搵工", "wan gung", 88000),
    ("搵錢", "wan cin", 86000),
    ("搵到", "wan dou", 86000),
    ("搵唔到", "wan m dou", 84000),
    ("傾偈", "king gai", 90000),
    ("吹水", "ceoi seoi", 84000),
    ("行街", "haang gaai", 88000),
    ("行山", "haang saan", 84000),
    ("瞓覺", "fan gaau", 88000),
    ("諗下", "nam haa", 84000),
    ("諗住", "nam zyu", 84000),
    ("諗法", "nam faat", 84000),
    ("畀我", "bei ngo", 86000),
    ("畀錢", "bei cin", 84000),
    ("搞掂", "gaau dim", 90000),
    ("搞唔掂", "gaau m dim", 84000),
    ("得閒", "dak haan", 86000),
    ("唔得閒", "m dak haan", 84000),
    ("啱啱", "ngaam ngaam", 88000),
    ("靚女", "leng neoi", 88000),
    ("靚仔", "leng zai", 88000),
    ("老細", "lou sai", 86000),
    ("細路仔", "sai lou zai", 82000),
    ("鍾意", "zung ji", 88000),
    ("好鍾意", "hou zung ji", 84000),
    ("唔鍾意", "m zung ji", 84000),
    ("好似", "hou ci", 86000),
    ("好正", "hou zeng", 84000),
    ("好食", "hou sik", 86000),
    ("好睇", "hou tai", 84000),
    ("好攰", "hou gui", 84000),
    ("好耐", "hou noi", 84000),
    ("仲有", "zung jau", 88000),
    ("仲未", "zung mei", 86000),
    ("除咗", "ceoi zo", 88000),
    ("為咗", "wai zo", 86000),
    ("打邊爐", "daa bin lou", 86000),
    ("凍檸茶", "dung ning caa", 86000),
    ("雲吞麵", "wan tan min", 86000),
    ("茶餐廳", "caa caan teng", 88000),
    ("菠蘿油", "bo lo jau", 84000),
    ("埋單", "maai daan", 86000),
    ("時間", "si gaan", 90000),
    ("朋友", "pang jau", 90000),
    ("開心", "hoi sam", 90000),
    ("方便", "fong bin", 86000),
    ("問題", "man tai", 90000),
    ("工作", "gung zok", 88000),
    ("生活", "sang wut", 88000),
    ("電話", "din waa", 88000),
    ("手機", "sau gei", 88000),
    ("電腦", "din nou", 88000),
    ("天氣", "tin hei", 88000),
    ("知道", "zi dou", 88000),
    ("唔知", "m zi", 88000),
    ("唔知道", "m zi dou", 86000),
    ("唔識", "m sik", 86000),
    ("唔明", "m ming", 86000),
    ("唔記得", "m gei dak", 86000),
    ("唔可以", "m ho ji", 86000),
    ("唔使", "m sai", 88000),
    ("唔會", "m wui", 88000),
    ("唔同", "m tung", 86000),
    ("可以", "ho ji", 90000),
    ("應該", "jing goi", 88000),
    ("覺得", "gok dak", 88000),
    ("地方", "dei fong", 88000),
    ("時候", "si hau", 88000),
    ("加油", "gaa jau", 88000),
    ("松煙", "cung jin", 82000),
    ("松煙輸入法", "cung jin syu jap faat", 80000),
]


def _find_opencc() -> tuple[Path, Path] | None:
    candidates = [
        (
            ROOT.parent / "songyan-ios/.local/engine/prefix/bin/opencc",
            ROOT.parent / "songyan-ios/.local/engine/prefix/share/opencc",
        ),
        (Path("/opt/homebrew/bin/opencc"), Path("/opt/homebrew/share/opencc")),
        (Path("/usr/local/bin/opencc"), Path("/usr/local/share/opencc")),
        (Path("/usr/bin/opencc"), Path("/usr/share/opencc")),
    ]
    for exe, share in candidates:
        if exe.is_file() and (share / "s2hk.json").is_file():
            return exe, share
    return None


def _convert_s2hk(lines: list[str], opencc: tuple[Path, Path] | None) -> list[str]:
    if not opencc or not lines:
        return lines
    exe, share = opencc
    payload = "\n".join(lines).encode("utf-8")
    out = subprocess.check_output(
        [str(exe), "-c", str(share / "s2hk.json")],
        input=payload,
    ).decode("utf-8")
    return out.splitlines()


def _load_hk_freq_prior(
    lexicon_path: Path,
    yue_dict_path: Path,
    opencc: tuple[Path, Path] | None,
) -> tuple[dict[str, int], dict[str, int]]:
    """Estimate HK Traditional character and phrase popularity from permissive Songyan stats."""
    char_raw: dict[str, int] = {}
    word_raw: dict[str, int] = {}

    if lexicon_path.is_file():
        lex = json.loads(lexicon_path.read_text(encoding="utf-8"))
        # Collect unique simplified chars and top words to batch-convert via s2hk
        simp_chars: dict[str, int] = {}
        simp_words: dict[str, int] = {}
        for row in lex["entries"]:
            w, freq = row[0], int(row[2])
            if len(w) == 1:
                if freq > simp_chars.get(w, 0):
                    simp_chars[w] = freq
            elif 2 <= len(w) <= 4 and freq >= 500:
                if freq > simp_words.get(w, 0):
                    simp_words[w] = freq
        c_keys = list(simp_chars.keys())
        c_hk = _convert_s2hk(c_keys, opencc)
        for src, dst in zip(c_keys, c_hk):
            f = simp_chars[src]
            if f > char_raw.get(dst, 0):
                char_raw[dst] = f
            # Never assign the full HK frequency prior to simplified-only variants
            # (`写`/`国`/`车`/`门`), otherwise identical weights sort simplified before
            # traditional (`寫`/`國`/`車`/`門`) by Unicode codepoint in HK Traditional mode.
            if src == dst and f > char_raw.get(src, 0):
                char_raw[src] = f

        w_keys = list(simp_words.keys())
        w_hk = _convert_s2hk(w_keys, opencc)
        for src, dst in zip(w_keys, w_hk):
            f = simp_words[src]
            if f > word_raw.get(dst, 0):
                word_raw[dst] = f

    if yue_dict_path.is_file():
        yue_items: dict[str, int] = {}
        in_body = False
        for line in yue_dict_path.read_text(encoding="utf-8").splitlines():
            if not in_body:
                if line.strip() == "...":
                    in_body = True
                continue
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            parts = s.split("\t")
            if len(parts) >= 3:
                w, wt = parts[0], int(parts[2])
                if wt > yue_items.get(w, 0):
                    yue_items[w] = wt
        y_keys = list(yue_items.keys())
        y_hk = _convert_s2hk(y_keys, opencc)
        for src, dst in zip(y_keys, y_hk):
            wt = yue_items[src]
            boost = wt * 15
            if len(dst) == 1:
                if boost > char_raw.get(dst, 0):
                    char_raw[dst] = boost
            else:
                if boost > word_raw.get(dst, 0):
                    word_raw[dst] = boost

    return char_raw, word_raw


def _load_unihan_kcantonese(unihan_zip: Path) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    if not unihan_zip.is_file():
        return out
    with zipfile.ZipFile(unihan_zip) as zf:
        with zf.open("Unihan_Readings.txt") as f:
            for line in f:
                s = line.decode("utf-8")
                if "\tkCantonese\t" not in s:
                    continue
                parts = s.strip().split("\t")
                if len(parts) < 3:
                    continue
                ch = chr(int(parts[0][2:], 16))
                syls: list[str] = []
                for tok in parts[2].split():
                    syl = TONE_STRIP_RE.sub("", tok.lower().strip())
                    if ALPHA_SYL_RE.match(syl) and syl not in syls:
                        syls.append(syl)
                if syls:
                    out[ch] = syls
    return out


def _scale_char_weight(ch: str, base_score: float, raw_freq: int) -> int:
    if ch in CORE_YUE_CHARS:
        return CORE_YUE_CHARS[ch]
    if raw_freq > 0:
        # Map raw corpus frequency smoothly into [200, 68000]
        w = int(round(200 + 67800 * min(1.0, math.log1p(raw_freq) / math.log1p(8_000_000))))
        return max(200, min(68000, w))
    # Common BMP CJK vs rare CJK extension characters
    cp = ord(ch)
    if 0x4E00 <= cp <= 0x9FFF:
        return 120 if base_score > -5.6 else 40
    return 15 if base_score > -5.6 else 5


def build_jyutping_dict(
    jp_tsv_gz: Path = DEFAULT_JP_TSV,
    unihan_zip: Path = DEFAULT_UNIHAN,
    yue_dict_path: Path = DEFAULT_YUE_DICT,
    lexicon_path: Path = DEFAULT_LEXICON,
    out_path: Path = DEFAULT_OUT,
    version: str = "2026-12-14",
    max_corroborated_words: int = 6000,
) -> dict[str, int]:
    if not jp_tsv_gz.is_file():
        raise FileNotFoundError(f"Jyutping lexicon TSV not found: {jp_tsv_gz}")

    opencc = _find_opencc()
    char_prior, word_prior = _load_hk_freq_prior(lexicon_path, yue_dict_path, opencc)
    unihan_cant = _load_unihan_kcantonese(unihan_zip)

    entries: dict[tuple[str, str], int] = {}

    def _add(word: str, jp: str, wt: int) -> None:
        syls = jp.split()
        if len(syls) != len(word):
            return
        if not all(ALPHA_SYL_RE.match(s) for s in syls):
            return
        k = (word, " ".join(syls))
        if k not in entries or wt > entries[k]:
            entries[k] = wt

    single_count = 0
    corroborated_candidates: list[tuple[int, str, str]] = []

    with gzip.open(jp_tsv_gz, "rt", encoding="utf-8") as f:
        for line in f:
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 2:
                continue
            w = parts[0].strip()
            jp = TONE_STRIP_RE.sub("", parts[1].strip().lower())
            # Strip tones on every syllable cleanly
            syls = [TONE_STRIP_RE.sub("", s) for s in parts[1].strip().lower().split()]
            if not w or len(syls) != len(w) or not all(ALPHA_SYL_RE.match(s) for s in syls):
                continue
            jp_clean = " ".join(syls)
            sc = float(parts[2]) if len(parts) >= 3 else -6.0

            if len(w) == 1:
                wt = _scale_char_weight(w, sc, char_prior.get(w, 0))
                _add(w, jp_clean, wt)
                single_count += 1
                # Add secondary standard Unihan kCantonese readings at 65% weight
                for alt in unihan_cant.get(w, []):
                    if alt != jp_clean:
                        _add(w, alt, max(5, int(wt * 0.65)))
            elif 2 <= len(w) <= 4:
                prior = word_prior.get(w, 0)
                if prior > 0:
                    corroborated_candidates.append((prior, w, jp_clean))

    # Add Unihan kCantonese characters not present in TSV (ensuring full Unicode-3.0 coverage)
    unihan_extra = 0
    for ch, syls in unihan_cant.items():
        if not any(k[0] == ch for k in ((ch, s) for s in syls) if k in entries):
            wt = _scale_char_weight(ch, -6.0, char_prior.get(ch, 0))
            for idx, syl in enumerate(syls):
                _add(ch, syl, wt if idx == 0 else max(5, int(wt * 0.65)))
            unihan_extra += 1

    # Add curated core everyday HK Cantonese phrases
    for w, jp, wt in CORE_JYUTPING_PHRASES:
        _add(w, jp, wt)

    # Add top corroborated 2-4 char HK Cantonese words from jyutping_lexicon.tsv.gz
    corroborated_candidates.sort(key=lambda x: (-x[0], x[1], x[2]))
    corroborated_added = 0
    if corroborated_candidates:
        max_prior = corroborated_candidates[0][0]
        for prior, w, jp in corroborated_candidates[:max_corroborated_words]:
            norm = math.log1p(prior) / math.log1p(max_prior) if max_prior > 0 else 0.0
            wt = max(400, min(75000, int(round(400 + 74600 * (norm ** 1.15)))))
            if (w, jp) not in entries:
                _add(w, jp, wt)
                corroborated_added += 1

    # Scale all weights into [1, 65000] so librime's uint16 table weight encoding never wraps
    # modulo 65536 (which otherwise demotes high-frequency core chars >65535 like 你/佢/去/食).
    max_wt = max(entries.values()) if entries else 0
    if max_wt > 65000:
        scale = 65000.0 / float(max_wt)
        for k, wt in list(entries.items()):
            entries[k] = max(1, min(65000, int(round(wt * scale))))

    rows = sorted(entries.items(), key=lambda kv: (len(kv[0][0]), -kv[1], kv[0][0], kv[0][1]))

    header = [
        "# Rime dictionary",
        "# encoding: utf-8",
        "# Songyan Cantonese Jyutping Dictionary (GPL-3.0-only).",
        "# Built cleanly from Unihan kCantonese (Unicode-3.0) and verified CC-BY-4.0 HK Jyutping",
        "# readings (`jyutping_lexicon.tsv.gz`, zero NC sources). Toneless standard LSHK Jyutping.",
        "# Regenerate via: python3 builder/build_jyutping_dict.py",
        "---",
        "name: dicts/songyan_jyutping_chars",
        f'version: "{version}"',
        "sort: by_weight",
        "use_preset_vocabulary: false",
        "...",
        "",
    ]
    body = [f"{w}\t{jp}\t{wt}" for (w, jp), wt in rows]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(header + body) + "\n", encoding="utf-8")

    return {
        "total_entries": len(rows),
        "single_char_entries": sum(1 for (w, _), _ in rows if len(w) == 1),
        "phrase_entries": sum(1 for (w, _), _ in rows if len(w) > 1),
        "tsv_singles": single_count,
        "unihan_extra_chars": unihan_extra,
        "corroborated_words_added": corroborated_added,
        "bytes": out_path.stat().st_size,
    }


def main() -> None:
    p = argparse.ArgumentParser(description="Build schema/dicts/songyan_jyutping_chars.dict.yaml")
    p.add_argument("--jp-tsv", type=Path, default=DEFAULT_JP_TSV)
    p.add_argument("--unihan", type=Path, default=DEFAULT_UNIHAN)
    p.add_argument("--yue-dict", type=Path, default=DEFAULT_YUE_DICT)
    p.add_argument("--lexicon", type=Path, default=DEFAULT_LEXICON)
    p.add_argument("--out", type=Path, default=DEFAULT_OUT)
    p.add_argument("--version", default="2026-12-14")
    p.add_argument("--max-words", type=int, default=6000)
    args = p.parse_args()
    stats = build_jyutping_dict(
        jp_tsv_gz=args.jp_tsv,
        unihan_zip=args.unihan,
        yue_dict_path=args.yue_dict,
        lexicon_path=args.lexicon,
        out_path=args.out,
        version=args.version,
        max_corroborated_words=args.max_words,
    )
    print(json.dumps(stats, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
