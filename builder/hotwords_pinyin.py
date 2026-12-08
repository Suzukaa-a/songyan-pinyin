"""
Songyan Pinyin Master-Lexicon Deduplication & Unihan Reading Resolver (GPL-3.0-only).

Loads the existing Songyan Pinyin master lexicon (from v4_lexicon_standard.json[.gz],
a packaged songyan-pinyin.zip, or prebuilt dicts/) to provide:
  1. Exact deduplication against the ~2.29M master dictionary (zero duplicate entries).
  2. Exact single-character allowed pinyin readings matching Songyan Pinyin's Unihan table.
  3. Zero-token deterministic pinyin resolution for monophonic words (~60-70% of candidates),
     plus constrained allowed-reading options for polyphonic words (eliminating LLM pinyin hallucinations).
  4. Top-1 collision lookup so hotwords never hijack high-frequency everyday words.
"""
from __future__ import annotations

import gzip
import json
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

_PURE_CJK_WORD_RE = re.compile(r"^[\u4e00-\u9fff]{2,8}$")
_VALID_SYLLABLE_RE = re.compile(r"^[a-z]{1,6}$")

# Unambiguous multi-character morphemes whose reading is invariant inside compound words.
# Guards against LLM prompt over-steering (e.g. turning `传奇` into `zhuan qi`).
INVARIANT_MORPHEME_READINGS: dict[str, tuple[str, ...]] = {
    "传奇": ("chuan", "qi"),
    "传说": ("chuan", "shuo"),
    "传承": ("chuan", "cheng"),
    "传统": ("chuan", "tong"),
    "传播": ("chuan", "bo"),
    "奇侠传": ("qi", "xia", "zhuan"),
    "呢喃": ("ni", "nan"),
    "银行": ("yin", "hang"),
    "音乐": ("yin", "yue"),
    "快乐": ("kuai", "le"),
    "乐园": ("le", "yuan"),
    "露营": ("lu", "ying"),
    "蓝调": ("lan", "diao"),
    "宿敌": ("su", "di"),
    "劲草": ("jing", "cao"),
    "主角": ("zhu", "jue"),
    "重制": ("chong", "zhi"),
    "重生": ("chong", "sheng"),
    "车载": ("che", "zai"),
    "侧载": ("ce", "zai"),
    "下载": ("xia", "zai"),
    "权重": ("quan", "zhong"),
    "古乐": ("gu", "yue"),
    "阿房": ("e", "pang"),
    "血泊": ("xue", "po"),
    "龟兹": ("qiu", "ci"),
    "单于": ("chan", "yu"),
    "吐蕃": ("tu", "bo"),
    "可汗": ("ke", "han"),
    "蔚来": ("wei", "lai"),
    "说服": ("shuo", "fu"),
    "潜渊": ("qian", "yuan"),
    "农场": ("nong", "chang"),
    "单口": ("dan", "kou"),
    "重磅": ("zhong", "bang"),
}


@dataclass
class PinyinPlan:
    word: str
    is_monophonic: bool
    auto_pinyin: str | None
    # For polyphonic words: list of (char, [allowed_readings_sorted_by_freq])
    char_options: list[tuple[str, list[str]]]


class MasterLexiconIndex:
    """In-memory index of Songyan Pinyin's master lexicon for dedup, reading validation, and collision checks."""

    def __init__(self) -> None:
        self.words: set[str] = set()
        self.pairs: set[tuple[str, str]] = set()
        # char -> dict[syllable, max_weight]
        self._char_weights: dict[str, dict[str, int]] = {}
        # pinyin_str -> (top_word, max_weight) for 2..8 char words
        self.top_by_pinyin: dict[str, tuple[str, int]] = {}
        self.char_readings: dict[str, list[str]] = {}
        self.valid_syllables: set[str] = set()

    def _add_entry(self, word: str, py: str, weight: int) -> None:
        if not word or not py:
            return
        self.words.add(word)
        self.pairs.add((word, py))
        if len(word) == 1:
            slot = self._char_weights.setdefault(word, {})
            if weight > slot.get(py, 0):
                slot[py] = weight
            self.valid_syllables.add(py)
        else:
            prev = self.top_by_pinyin.get(py)
            if prev is None or weight > prev[1]:
                self.top_by_pinyin[py] = (word, weight)

    def _finalize(self) -> None:
        self.char_readings = {}
        for ch, weights in self._char_weights.items():
            # Sort readings by descending frequency; drop ultra-rare noise (<0.5% of top reading
            # when top reading is very common) only when deciding "effectively monophonic" later,
            # while keeping ALL legitimate readings in char_readings for validation.
            ordered = [py for py, _ in sorted(weights.items(), key=lambda kv: (-kv[1], kv[0]))]
            self.char_readings[ch] = ordered

    @classmethod
    def from_lexicon_json(cls, path: Path) -> "MasterLexiconIndex":
        idx = cls()
        if path.suffix == ".gz":
            with gzip.open(path, "rt", encoding="utf-8") as f:
                data = json.load(f)
        else:
            data = json.loads(path.read_text(encoding="utf-8"))
        for row in data["entries"]:
            w, py, wt = row[0], row[1], int(row[2])
            idx._add_entry(w, py, wt)
        idx._finalize()
        return idx

    @classmethod
    def from_dict_lines(cls, lines: Iterable[str]) -> "MasterLexiconIndex":
        idx = cls()
        idx._ingest_dict_lines(lines)
        idx._finalize()
        return idx

    def _ingest_dict_lines(self, lines: Iterable[str]) -> None:
        in_body = False
        for line in lines:
            if not in_body:
                if line.strip() == "...":
                    in_body = True
                continue
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            parts = s.split("\t")
            if len(parts) < 2:
                continue
            w = parts[0]
            py = parts[1]
            wt = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 1
            self._add_entry(w, py, wt)

    @classmethod
    def from_release_zip(cls, zip_path: Path) -> "MasterLexiconIndex":
        idx = cls()
        with zipfile.ZipFile(zip_path, "r") as zf:
            for name in ("dicts/songyan_base.dict.yaml", "dicts/songyan_extend.dict.yaml"):
                if name in zf.namelist():
                    with zf.open(name, "r") as fp:
                        idx._ingest_dict_lines(line.decode("utf-8") for line in fp)
        idx._finalize()
        return idx

    @classmethod
    def from_dicts_dir(cls, dicts_dir: Path) -> "MasterLexiconIndex":
        idx = cls()
        for name in ("songyan_base.dict.yaml", "songyan_extend.dict.yaml"):
            p = dicts_dir / name
            if p.is_file():
                with p.open("r", encoding="utf-8") as fp:
                    idx._ingest_dict_lines(fp)
        idx._finalize()
        return idx

    def has_word(self, word: str) -> bool:
        return word in self.words

    def has_pair(self, word: str, py: str) -> bool:
        return (word, py) in self.pairs

    def plan_pinyin(self, word: str) -> PinyinPlan | None:
        """Build a reading plan for a 2..8 CJK word using Songyan's exact character readings."""
        if not _PURE_CJK_WORD_RE.fullmatch(word):
            return None
        # Lock unambiguous invariant morpheme positions (e.g. 传奇=chuan qi, 阿房=e pang, 血泊=xue po)
        # so neither monophonic resolution nor LLM selection can ever misread them.
        locked: dict[int, str] = {}
        for morph, expected in INVARIANT_MORPHEME_READINGS.items():
            start = 0
            while True:
                pos = word.find(morph, start)
                if pos < 0:
                    break
                for offset, syl in enumerate(expected):
                    locked[pos + offset] = syl
                start = pos + 1

        options: list[tuple[str, list[str]]] = []
        all_mono = True
        auto_parts: list[str] = []
        for idx, ch in enumerate(word):
            readings = self.char_readings.get(ch)
            if not readings:
                return None
            if idx in locked and _VALID_SYLLABLE_RE.fullmatch(locked[idx]):
                syl = locked[idx]
                auto_parts.append(syl)
                options.append((ch, [syl]))
                continue
            # Keep top 5 plausible readings for LLM selection; mark effectively monophonic
            # only if the character literally has 1 reading OR secondary reading is < 0.2% of primary.
            weights = self._char_weights[ch]
            top_w = weights[readings[0]]
            significant = [r for r in readings if len(readings) == 1 or weights[r] * 500 >= top_w]
            if not significant:
                significant = [readings[0]]
            if len(significant) > 1:
                all_mono = False
            auto_parts.append(significant[0])
            options.append((ch, readings[:6]))
        return PinyinPlan(
            word=word,
            is_monophonic=all_mono,
            auto_pinyin=" ".join(auto_parts) if all_mono else None,
            char_options=options,
        )

    def validate_pinyin(self, word: str, pinyin: str) -> tuple[bool, str]:
        """Strictly verify that `pinyin` matches `word` syllable-for-syllable against allowed readings."""
        if not _PURE_CJK_WORD_RE.fullmatch(word):
            return False, "invalid_word"
        syllables = pinyin.strip().lower().split()
        if len(syllables) != len(word):
            return False, f"syllable_count_mismatch({len(syllables)}!={len(word)})"
        locked_positions: dict[int, str] = {}
        for morph, expected in INVARIANT_MORPHEME_READINGS.items():
            start = 0
            while True:
                pos = word.find(morph, start)
                if pos < 0:
                    break
                for offset, syl in enumerate(expected):
                    locked_positions[pos + offset] = syl
                start = pos + 1

        norm_syls: list[str] = []
        for idx, (ch, syl) in enumerate(zip(word, syllables)):
            # Normalize u: / ü -> v to match Rime's songyan_algebra convention
            syl_norm = syl.replace("ü", "v").replace("u:", "v")
            if not _VALID_SYLLABLE_RE.fullmatch(syl_norm):
                return False, f"bad_syllable({syl})"
            if idx in locked_positions:
                if syl_norm != locked_positions[idx]:
                    return False, f"invariant_morpheme({ch}:{syl_norm}!={locked_positions[idx]})"
            else:
                allowed = self.char_readings.get(ch, [])
                if syl_norm not in allowed:
                    return False, f"reading_not_in_unihan({ch}:{syl_norm} not in {allowed[:5]})"
            norm_syls.append(syl_norm)
        return True, "ok"

    def safe_weight(self, pinyin: str, base_weight: int, max_weight: int = 8000) -> int:
        """
        Compute a calibrated hotword weight that NEVER hijacks an existing high-frequency
        master dictionary Top-1 word sharing the exact same full pinyin.
        """
        w = max(50, min(base_weight, max_weight))
        existing = self.top_by_pinyin.get(pinyin)
        if existing is not None:
            _existing_word, existing_w = existing
            # If an established word already occupies this exact pinyin (weight >= 150),
            # cap strictly below it so everyday typing (e.g. 乾坤=491, 通车=261, 薛家=259)
            # is never hijacked while keeping the hotword right at candidate #2/#3.
            if existing_w >= 150:
                ratio = 0.55 if existing_w >= 500 else 0.70
                w = min(w, max(50, int(existing_w * ratio)))
        return w
