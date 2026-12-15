"""
Build `schema/dicts/songyan_yue.dict.yaml` (toggleable Cantonese lexicon for Songyan Pinyin,
GPL-3.0-only).

Design goals:
  1. 100% clean-room strictly-permissive data:
       - Unihan.zip (Unicode-3.0) for official Mandarin pinyin readings (`kTGHZ2013`,
         `kXHC1983`, `kMandarin`, `kHanyuPinyin`) and `kCantonese` coverage.
       - Strictly-permissive Cantonese corpora registered in DATA_SOURCES.lock (zero NC):
           * HKCanCor (CC-BY-4.0 via pycantonese MIT)
           * Mozilla Common Voice 22.0 yue + zh-HK (CC0-1.0)
           * Cantonese-Written Chinese Parallel Corpus (CC0-1.0)
           * HPLT 3.0 yue_Hant (CC0-1.0)
           * Meta BOUQuET yue_Hant (CC-BY-4.0)
           * FineWeb-2 yue_Hani (ODC-By-1.0)
       - Curated everyday Cantonese core lexicon (Songyan Contributors, GPL-3.0-only).
       - Zero third-party Rime dictionaries or non-permissive wordlists.
  2. Strict 413-syllable Mandarin pinyin compliance:
       Every syllable emitted is validated against the 413 standard Mandarin syllables in
       `songyan_algebra.yaml`, so full pinyin, Xiaohé / Ziranma / Microsoft double pinyin,
       all 11 fuzzy pinyin pairs, and 9-key / 14-key compact layouts all work seamlessly.
  3. Dual-script friendly normalization:
       Normalized via OpenCC `hk2s.json` to match `songyan_base`/`songyan_extend` while
       preserving the 3 Cantonese-distinct glyphs (`係`, `搵`, `嗰`) that `s2hk.json`
       cannot restore if merged, so BOTH Simplified and HK Traditional modes render natively.
  4. Calibrated weights against `songyan_base`:
       - Core Cantonese single characters land on page 1 without displacing #1 Mandarin chars.
       - Everyday Cantonese phrases (`唔该`, `点解`, `冇问题`, `佢哋`, `喺度`, `乜嘢`,
         `返嚟`, `食咗饭`, `睇戏`, `搵工`, `倾偈`, `靓女`, `咁样`, `而家`, `听日`, ...)
         surface immediately at #1 when their pinyin sequence is unique or Cantonese-dominant.
       - Dual natural readings included for key Cantonese characters where Mandarin-pinyin
         users commonly type either spelling (e.g. `睇` di/ti, `哋` di/die, `嘅` ge/kai,
         `咁` gan/han, `偈` ji/jie, `㗎` jia/ga, `嗰` ge/guo, `呢` ne/ni).

Usage:
  python3 builder/build_yue_dict.py
"""
from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import unicodedata
import zipfile
from collections import Counter
from itertools import product
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_UNIHAN = ROOT / ".local/sources/Unihan.zip"
DEFAULT_LEXICON = ROOT / ".local/v4_lexicon_standard.json"
DEFAULT_CORPUS_DIR = ROOT.parent / "songyan-lm/.local/cantonese_corpus"
DEFAULT_OUT = ROOT / "schema/dicts/songyan_yue.dict.yaml"

CJK_SEG_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]{2,}")

# Glyphs preserved through hk2s so s2hk and Simplified modes both stay authentic.
PROTECT_GLYPHS = {"係": "\ue001", "搵": "\ue002", "嗰": "\ue003", "𠮶": "\ue003"}
UNPROTECT_GLYPHS = {"\ue001": "係", "\ue002": "搵", "\ue003": "嗰"}

# Characters strongly signaling Cantonese lexicon entries.
YUE_MARKERS = set(
    "唔喺係冇咗啲佢哋嘅咁噉嘢㗎嗰睇嚟搵揾偈乜咪啩噃啫咋嘛喇啰咩吖掂靓仲返瞓谂畀俾喐啱攰唞啖嘞晒嬲乸黐氹拎抌悭捱煲镬曳"
)

# Everyday Mandarin-pinyin readings for Cantonese-characteristic characters (primary first,
# all strictly within the 413 standard Mandarin syllables).
YUE_CHAR_READINGS: dict[str, list[str]] = {
    "唔": ["wu"],
    "喺": ["hai", "xi"],
    "係": ["hai", "xi"],
    "冇": ["mou", "mao"],
    "咗": ["zuo"],
    "啲": ["di"],
    "佢": ["qu"],
    "哋": ["dei", "di", "die"],
    "嘅": ["ge", "kai"],
    "咁": ["gan", "han"],
    "噉": ["gan", "dan"],
    "嘢": ["ye"],
    "㗎": ["jia", "ga"],
    "嗰": ["ge", "guo"],
    "睇": ["tai", "di", "ti"],
    "嚟": ["li", "lai"],
    "搵": ["wan", "wen"],
    "揾": ["wan", "wen"],
    "偈": ["ji", "jie"],
    "乜": ["mie"],
    "咪": ["mi"],
    "啩": ["gua"],
    "噃": ["bo", "fan"],
    "啫": ["zhe"],
    "咋": ["za"],
    "嘛": ["ma"],
    "喇": ["la"],
    "啰": ["luo"],
    "咩": ["mie"],
    "吖": ["a", "ya"],
    "呀": ["ya"],
    "喂": ["wei"],
    "掂": ["dian"],
    "靓": ["liang"],
    "攞": ["luo"],
    "瞓": ["fen", "fan"],
    "谂": ["shen"],
    "畀": ["bei", "bi"],
    "俾": ["bei", "bi"],
    "喐": ["yu"],
    "啱": ["yan", "an"],
    "攰": ["gui"],
    "唞": ["tou"],
    "啖": ["dan"],
    "嘞": ["le"],
    "晒": ["shai"],
    "嬲": ["niao"],
    "乸": ["na"],
    "黐": ["chi"],
    "氹": ["dang"],
    "拎": ["lin", "ling"],
    "抌": ["dan"],
    "悭": ["qian"],
    "捱": ["ai"],
    "煲": ["bao"],
    "镬": ["huo"],
    "曳": ["ye"],
    "仲": ["zhong"],
    "行": ["xing"],
    "还": ["huan"],
    "得": ["de"],
    "地": ["di"],
    "着": ["zhao"],
    "长": ["chang"],
    "重": ["zhong"],
    "呢": ["ne", "ni"],
    "几": ["ji"],
    "好": ["hao"],
    "会": ["hui"],
    "都": ["dou"],
    "为": ["wei"],
    "弹": ["tan"],
    "系": ["xi"],
    "的": ["de"],
    "个": ["ge"],
    "只": ["zhi"],
    "少": ["shao"],
    "差": ["chai"],
    "中": ["zhong"],
    "干": ["gan"],
    "倒": ["dao"],
    "看": ["kan"],
    "给": ["gei"],
    "没": ["mei"],
    "了": ["le"],
    "发": ["fa"],
    "落": ["luo"],
    "数": ["shu"],
    "便": ["bian"],
    "平": ["ping"],
    "贵": ["gui"],
    "应": ["ying"],
    "该": ["gai"],
    "难": ["nan"],
    "乐": ["le"],
    "相": ["xiang"],
    "传": ["chuan"],
    "调": ["diao"],
    "假": ["jia"],
    "转": ["zhuan"],
    "度": ["du"],
    "过": ["guo"],
    "空": ["kong"],
    "分": ["fen"],
    "切": ["qie"],
    "降": ["jiang"],
    "露": ["lu"],
    "塞": ["sai"],
    "担": ["dan"],
    "强": ["qiang"],
    "省": ["sheng"],
    "教": ["jiao"],
    "量": ["liang"],
    "称": ["cheng"],
    "供": ["gong"],
    "禁": ["jin"],
    "累": ["lei"],
    "盛": ["sheng"],
    "似": ["si"],
    "朝": ["zhao"],
    "背": ["bei"],
    "散": ["san"],
    "奇": ["qi"],
    "更": ["geng"],
    "当": ["dang"],
    "处": ["chu"],
    "要": ["yao"],
    "间": ["jian"],
    "将": ["jiang"],
    "正": ["zheng"],
    "片": ["pian"],
    "划": ["hua"],
    "解": ["jie"],
    "系": ["xi"],
}

# Core Cantonese single characters with page-1 calibrated weights (never overrides Mandarin #1).
CORE_SINGLE_CHARS: list[tuple[str, str, int]] = [
    ("唔", "wu", 6500),
    ("唔", "en", 2500),
    ("喺", "hai", 6500),
    ("喺", "xi", 5500),
    ("係", "hai", 7500),
    ("係", "xi", 6000),
    ("冇", "mou", 6500),
    ("冇", "mao", 5500),
    ("咗", "zuo", 6500),
    ("啲", "di", 6200),
    ("佢", "qu", 6500),
    ("哋", "dei", 7500),
    ("哋", "di", 5800),
    ("哋", "die", 5800),
    ("嘅", "ge", 8000),
    ("嘅", "kai", 4500),
    ("咁", "gan", 5500),
    ("咁", "han", 3200),
    ("噉", "gan", 2400),
    ("噉", "dan", 1800),
    ("嘢", "ye", 6500),
    ("㗎", "jia", 5000),
    ("㗎", "ga", 5000),
    ("嗰", "ge", 4800),
    ("嗰", "guo", 4200),
    ("睇", "tai", 5500),
    ("睇", "di", 4500),
    ("睇", "ti", 4500),
    ("嚟", "li", 5500),
    ("嚟", "lai", 4500),
    ("搵", "wan", 5500),
    ("搵", "wen", 5000),
    ("揾", "wan", 2800),
    ("揾", "wen", 2800),
    ("偈", "ji", 3200),
    ("偈", "jie", 3200),
    ("乜", "mie", 5000),
    ("咪", "mi", 3800),
    ("啩", "gua", 3600),
    ("噃", "bo", 2800),
    ("噃", "fan", 1800),
    ("啫", "zhe", 3800),
    ("咋", "za", 3200),
    ("嘛", "ma", 3000),
    ("喇", "la", 3200),
    ("啰", "luo", 3800),
    ("咩", "mie", 4800),
    ("吖", "a", 2800),
    ("吖", "ya", 2200),
    ("掂", "dian", 3500),
    ("靓", "liang", 5000),
    ("攞", "luo", 4200),
    ("瞓", "fen", 4500),
    ("瞓", "fan", 4200),
    ("谂", "shen", 4200),
    ("畀", "bei", 5000),
    ("畀", "bi", 4200),
    ("俾", "bei", 4200),
    ("俾", "bi", 3500),
    ("喐", "yu", 2600),
    ("啱", "yan", 3200),
    ("啱", "an", 3200),
    ("攰", "gui", 3500),
    ("唞", "tou", 2800),
    ("啖", "dan", 2400),
    ("嘞", "le", 2800),
    ("晒", "shai", 2800),
    ("嬲", "niao", 3200),
    ("乸", "na", 2000),
    ("黐", "chi", 2600),
    ("氹", "dang", 2200),
    ("拎", "lin", 3200),
    ("拎", "ling", 2800),
    ("抌", "dan", 2200),
    ("悭", "qian", 2400),
    ("捱", "ai", 2400),
    ("煲", "bao", 2600),
    ("镬", "huo", 2400),
    ("曳", "ye", 2200),
]

# Curated core everyday Cantonese phrases (word, explicit_pinyin_override_or_None, weight).
# These guarantee rock-solid top-1 coverage for the most frequent spoken expressions.
CORE_PHRASES: list[tuple[str, str | None, int]] = [
    # Pronouns & demonstratives
    ("我哋", None, 9500),
    ("你哋", None, 8500),
    ("佢哋", None, 9000),
    ("呢个", None, 8000),
    ("呢啲", None, 7500),
    ("呢度", None, 7000),
    ("呢边", None, 6000),
    ("呢排", None, 4800),
    ("呢次", None, 4800),
    ("呢阵时", None, 4200),
    ("嗰个", None, 7500),
    ("嗰啲", None, 7000),
    ("嗰度", None, 6500),
    ("嗰边", None, 5500),
    ("嗰阵", None, 5800),
    ("嗰阵时", None, 4800),
    ("嗰次", None, 4500),
    ("嗰日", None, 4500),
    ("边个", None, 7500),
    ("边度", None, 7000),
    ("边啲", None, 5000),
    ("边只", None, 4200),
    ("边间", None, 4500),
    ("边位", None, 4500),
    ("乜嘢", None, 8500),
    ("乜事", None, 5500),
    ("乜都", None, 5000),
    ("乜鬼", None, 4500),
    ("做乜", None, 6500),
    ("做乜嘢", None, 5500),
    ("讲乜", None, 4800),
    ("睇乜", None, 4500),
    ("食乜", None, 4500),
    ("饮乜", None, 4200),
    ("买乜", None, 4200),
    ("惊乜", None, 4000),
    ("一啲", None, 7500),
    ("有啲", None, 7000),
    ("啲嘢", None, 6500),
    ("好啲", None, 5500),
    ("多啲", None, 5500),
    ("少啲", None, 5000),
    ("快啲", None, 6000),
    ("慢啲", None, 4800),
    ("早啲", None, 5500),
    ("迟啲", None, 5800),
    ("大啲", None, 4500),
    ("细啲", None, 4500),
    ("平啲", None, 4500),
    ("贵啲", None, 4500),
    # Core copula, negation, politeness, questions
    ("唔该", None, 9500),
    ("唔该晒", None, 7500),
    ("唔好意思", None, 8500),
    ("唔使客气", None, 7500),
    ("唔客气", None, 6500),
    ("唔紧要", None, 7000),
    ("唔使", None, 7500),
    ("唔洗", None, 5500),
    ("唔係", None, 9000),
    ("唔系", None, 4000),
    ("唔好", None, 7500),
    ("唔同", None, 7000),
    ("唔会", None, 7500),
    ("唔知", None, 7500),
    ("唔知道", None, 6000),
    ("唔识", None, 6500),
    ("唔明", None, 6000),
    ("唔记得", None, 6800),
    ("唔可以", None, 7000),
    ("唔得", None, 6800),
    ("唔得闲", None, 7000),
    ("唔够", None, 5800),
    ("唔怕", None, 5500),
    ("唔错", None, 6000),
    ("唔算", None, 5200),
    ("唔想", None, 6000),
    ("唔肯", None, 5500),
    ("唔准", None, 5200),
    ("唔啱", None, 6000),
    ("唔开心", None, 6000),
    ("唔舒服", None, 6500),
    ("唔方便", None, 5500),
    ("唔容易", None, 5200),
    ("唔需要", None, 5500),
    ("唔应该", None, 5500),
    ("唔一定", None, 5500),
    ("唔怪得", None, 6500),
    ("唔怪之得", None, 5500),
    ("唔止", None, 5200),
    ("唔单止", None, 5800),
    ("唔理", None, 5000),
    ("唔睬", None, 4500),
    ("唔觉意", None, 5200),
    ("唔小心", None, 5800),
    ("唔掂", None, 5800),
    ("唔妥", None, 5200),
    ("唔见咗", None, 6500),
    ("唔少", None, 6500),
    ("唔係咁", None, 5200),
    ("唔係呀嘛", None, 5500),
    ("对唔住", None, 7500),
    ("多谢晒", None, 6800),
    ("係咪", None, 8500),
    ("係呀", None, 7000),
    ("係唔係", None, 7200),
    ("係啰", None, 6000),
    ("係啦", None, 6000),
    ("係啩", None, 5000),
    ("係咩", None, 6000),
    ("即係", None, 8500),
    ("都係", None, 8500),
    ("就係", None, 8500),
    ("真係", None, 8500),
    ("只係", None, 7000),
    ("又係", None, 6500),
    ("仲係", None, 6800),
    ("亦都", None, 7500),
    ("亦都係", None, 6500),
    ("定係", None, 6800),
    ("或者係", None, 5800),
    ("本来係", None, 5500),
    ("原来係", None, 6000),
    ("应该係", None, 6000),
    ("可能係", None, 5800),
    ("一定係", None, 5800),
    ("好似係", None, 6000),
    ("真係㗎", None, 5800),
    ("係咪真㗎", None, 5500),
    ("点解", None, 9000),
    ("点样", None, 8500),
    ("点算", None, 7500),
    ("点知", None, 6500),
    ("点会", None, 6500),
    ("点先", None, 5500),
    ("点做", None, 6000),
    ("点讲", None, 6000),
    ("点都好", None, 5500),
    ("冇问题", None, 9000),
    ("冇事", None, 7500),
    ("冇用", None, 6500),
    ("冇错", None, 6800),
    ("冇办法", None, 7000),
    ("冇所谓", None, 7000),
    ("冇关系", None, 6200),
    ("冇晒", None, 6500),
    ("冇理由", None, 6000),
    ("冇可能", None, 6000),
    ("冇意思", None, 5800),
    ("冇心机", None, 5800),
    ("冇时间", None, 6200),
    ("冇钱", None, 6500),
    ("冇人", None, 6200),
    ("冇嘢", None, 6800),
    ("冇得", None, 5500),
    ("冇得顶", None, 6200),
    ("冇得倾", None, 5500),
    ("冇得弹", None, 5500),
    ("冇眼睇", None, 6000),
    ("冇厘头", None, 5500),
    ("冇计", None, 5800),
    ("冇瘾", None, 5200),
    ("有冇", None, 8000),
    ("有冇搞错", None, 7000),
    # 咁 / 几 / 好 / 仲
    ("咁样", None, 8500),
    ("噉样", None, 5000),
    ("咁多", None, 7500),
    ("咁少", None, 6000),
    ("咁好", None, 6500),
    ("咁大", None, 6000),
    ("咁细", None, 5500),
    ("咁耐", None, 6500),
    ("咁快", None, 6500),
    ("咁慢", None, 5500),
    ("咁迟", None, 5800),
    ("咁早", None, 5800),
    ("咁贵", None, 5800),
    ("咁平", None, 5500),
    ("咁靓", None, 6000),
    ("咁劲", None, 6000),
    ("咁正", None, 5800),
    ("咁搞笑", None, 5500),
    ("咁犀利", None, 5800),
    ("咁就", None, 6000),
    ("咁即係", None, 5500),
    ("咁点算", None, 5800),
    ("几时", None, 7500),
    ("几多", None, 7500),
    ("几好", None, 6800),
    ("几大", None, 5500),
    ("几耐", None, 6500),
    ("几靓", None, 5800),
    ("几贵", None, 5500),
    ("几劲", None, 5500),
    ("几正", None, 5500),
    ("几开心", None, 5200),
    ("好似", None, 7500),
    ("好嘢", None, 6800),
    ("好正", None, 6500),
    ("好劲", None, 6500),
    ("好靓", None, 6800),
    ("好睇", None, 6800),
    ("好食", None, 6800),
    ("好饮", None, 6000),
    ("好彩", None, 6800),
    ("好耐", None, 6800),
    ("好唔好", None, 6500),
    ("好攰", None, 6500),
    ("好冻", None, 6000),
    ("好嬲", None, 5800),
    ("好惊", None, 5800),
    ("好惨", None, 5800),
    ("好得意", None, 6200),
    ("好犀利", None, 6500),
    ("好抵", None, 6000),
    ("好平", None, 5500),
    ("好得闲", None, 5800),
    ("好钟意", None, 6500),
    ("唔钟意", None, 6200),
    ("钟意", None, 3500),  # Keep 中医(8064) #1, 钟意 #2
    ("仲有", None, 7500),
    ("仲未", None, 7200),
    ("仲要", None, 6500),
    ("仲可以", None, 6000),
    ("仲好", None, 6000),
    ("仲多", None, 5500),
    ("仲贵", None, 5000),
    ("仲快", None, 5000),
    # Location, motion & aspect (喺, 咗, 嚟, 返)
    ("喺度", None, 8500),
    ("喺边", None, 7000),
    ("喺边度", None, 7000),
    ("喺屋企", None, 6800),
    ("喺公司", None, 6000),
    ("喺香港", None, 6500),
    ("喺街", None, 5500),
    ("除咗", None, 8000),
    ("为咗", None, 7500),
    ("出咗", None, 7000),
    ("入咗", None, 6000),
    ("去咗", None, 7200),
    ("嚟咗", None, 6800),
    ("买咗", None, 6800),
    ("卖咗", None, 5800),
    ("做咗", None, 6800),
    ("讲咗", None, 6500),
    ("听咗", None, 6000),
    ("睇咗", None, 6800),
    ("食咗", None, 7200),
    ("食咗饭", None, 7000),
    ("食咗饭未", None, 6800),
    ("饮咗", None, 6000),
    ("写咗", None, 5800),
    ("搵咗", None, 6200),
    ("攞咗", None, 5800),
    ("拎咗", None, 5800),
    ("畀咗", None, 6000),
    ("俾咗", None, 5500),
    ("返嚟", None, 8000),
    ("返去", None, 7200),
    ("返屋企", None, 7200),
    ("返工", None, 7500),
    ("放工", None, 7200),
    ("返学", None, 6800),
    ("过嚟", None, 7500),
    ("出嚟", None, 7500),
    ("入嚟", None, 6500),
    ("上嚟", None, 6500),
    ("落嚟", None, 6500),
    ("攞嚟", None, 6000),
    ("拎嚟", None, 5800),
    ("带嚟", None, 6200),
    ("嚟讲", None, 7500),
    ("嚟睇", None, 6200),
    ("嚟做", None, 6000),
    ("行嚟行去", None, 5800),
    # Verbs & daily life
    ("睇戏", None, 7500),
    ("睇书", None, 6500),
    ("睇电视", None, 6200),
    ("睇医生", None, 6500),
    ("睇下", None, 7500),
    ("睇到", None, 7200),
    ("睇唔到", None, 6800),
    ("睇唔起", None, 6500),
    ("睇死", None, 5500),
    ("睇清楚", None, 6000),
    ("睇波", None, 6000),
    ("搵工", None, 7500),
    ("搵钱", None, 7200),
    ("搵食", None, 7000),
    ("搵到", None, 7500),
    ("搵唔到", None, 7200),
    ("搵人", None, 6500),
    ("搵你", None, 6500),
    ("搵我", None, 6500),
    ("搵日", None, 6200),
    ("搵笨", None, 5800),
    ("倾偈", None, 7800),
    ("吹水", None, 6500),
    ("食嘢", None, 7200),
    ("饮嘢", None, 6500),
    ("买嘢", None, 7000),
    ("饮茶", None, 6800),
    ("饮早茶", None, 6000),
    ("行街", None, 7200),
    ("行山", None, 6500),
    ("瞓觉", "fen jiao", 7800),
    ("瞓醒", None, 6500),
    ("瞓唔着", "fen wu zhao", 6800),
    ("谂下", None, 7000),
    ("谂起", None, 6800),
    ("谂到", None, 6800),
    ("谂唔到", None, 6500),
    ("谂住", None, 7000),
    ("谂法", None, 6800),
    ("谂清楚", None, 6000),
    ("谂办法", None, 6200),
    ("谂计", None, 5800),
    ("畀我", None, 7200),
    ("畀你", None, 6800),
    ("畀佢", None, 6800),
    ("畀钱", None, 7000),
    ("畀面", None, 6500),
    ("畀心机", None, 6500),
    ("畀人", None, 6500),
    ("俾我", None, 6200),
    ("俾你", None, 5800),
    ("俾佢", None, 5800),
    ("俾钱", None, 6000),
    ("俾面", None, 5800),
    ("俾人", None, 5800),
    ("搞掂", None, 8000),
    ("搞唔掂", None, 6800),
    ("搞错", None, 6500),
    ("搞乜", None, 6200),
    ("搞乜鬼", None, 6000),
    ("搞边科", None, 5800),
    ("得闲", None, 7200),
    ("早唞", None, 6800),
    ("唞下", None, 5800),
    ("喐动", None, 5200),
    ("唔好喐", None, 5500),
    ("啱啱", None, 7500),
    ("啱晒", None, 6000),
    ("啱听", None, 5500),
    ("啱数", None, 5500),
    ("执笠", None, 6500),
    ("炒鱿鱼", None, 6000),
    ("秘捞", None, 5800),
    ("炒散", None, 5800),
    ("射波", None, 5500),
    ("蛇王", None, 5500),
    ("搏命", None, 5800),
    ("捱夜", None, 6200),
    ("出粮", None, 6500),
    ("加人工", None, 6000),
    ("使钱", None, 6000),
    ("悭钱", None, 6200),
    ("找数", None, 6000),
    ("埋单", None, 6500),
    ("打边炉", None, 7000),
    ("煲汤", None, 6500),
    ("老火汤", None, 6200),
    ("煲剧", None, 6500),
    ("打机", None, 6500),
    ("踢波", None, 6000),
    ("打波", None, 6000),
    ("游水", None, 6000),
    ("拍拖", None, 6800),
    # People, nouns, food, slang
    ("屋企", None, 8500),
    ("屋企人", None, 7500),
    ("老细", None, 7500),
    ("老豆", None, 6800),
    ("细佬", None, 6800),
    ("细妹", None, 6200),
    ("细路", None, 6500),
    ("细路仔", None, 6800),
    ("细路哥", None, 6000),
    ("靓女", None, 8000),
    ("靓仔", None, 8000),
    ("后生", None, 6000),
    ("后生仔", None, 6500),
    ("后生女", None, 6200),
    ("鬼佬", None, 6500),
    ("师奶", None, 6500),
    ("差佬", None, 6000),
    ("伙记", None, 6000),
    ("麻麻地", "ma ma di", 6800),
    ("求其", None, 6500),
    ("是但", None, 6500),
    ("是旦", None, 6500),
    ("抵死", None, 6500),
    ("抵买", None, 6000),
    ("抵食", None, 6000),
    ("犀利", None, 7000),
    ("核突", None, 6200),
    ("肉酸", None, 6000),
    ("样衰", None, 6200),
    ("衰仔", None, 6200),
    ("衰人", None, 5800),
    ("衰嘢", None, 5800),
    ("衰咗", None, 6000),
    ("大镬", None, 6500),
    ("大件事", None, 6000),
    ("湿碎", None, 6200),
    ("巴闭", None, 6200),
    ("架势", None, 6000),
    ("威水", None, 6000),
    ("型仔", None, 6000),
    ("醒目", None, 6200),
    ("论尽", None, 5800),
    ("大头虾", None, 6000),
    ("百厌", None, 5800),
    ("乖仔", None, 6000),
    ("乖女", None, 6000),
    ("黐线", None, 6800),
    ("黐埋", None, 5200),
    ("冻柠茶", None, 6500),
    ("车仔面", None, 6200),
    ("云吞面", None, 6500),
    ("干炒牛河", None, 6500),
    ("菠萝油", None, 6500),
    ("蛋挞", None, 6000),
    ("糖水", None, 6000),
    # Time expressions
    ("而家", None, 8500),
    ("依家", None, 7800),
    ("听日", None, 8500),
    ("听朝", "ting zhao", 6500),
    ("琴日", None, 7800),
    ("寻日", None, 7200),
    ("琴晚", None, 7000),
    ("寻晚", None, 6800),
    ("今朝", "jin zhao", 6800),
    ("晏昼", None, 6800),
    ("头先", None, 7500),
    ("正话", None, 5800),
    ("一阵", None, 6000),
    ("一阵间", None, 6500),
]

# Reject broken corpus fragments and formal parliamentary/bureaucratic boilerplate.
NOISE_SUBSTRINGS = (
    "二零", "一九", "咧係", "修正案", "议案", "条例草案", "委员会", "立法会",
    "财政预算", "施政报告", "政府部门", "保安局", "医务卫生", "发展局", "运输及",
    "房屋局", "民政及", "商务及", "财经事务", "政制及", "特区政府", "行政长官",
    "动议", "审议", "咨询", "条例", "法案", "草案", "拨款", "公营", "规管",
)

# Characters that should NOT start or end a mined multi-char Cantonese phrase (they are
# standalone function particles that belong in sentence composition, not compound entries).
FORBID_START = set("嘅咗啲吖呀啦喇啰嘛啩啫咋咩呢岁速")
FORBID_END = set("嘅吖呀啦喇啰嘛啩啫咋咩呢都也会的了在和与及或而于一唔嗰就咁")


def _find_opencc() -> tuple[Path, Path]:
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
        if exe.is_file() and (share / "hk2s.json").is_file():
            return exe, share
    raise FileNotFoundError("opencc binary with hk2s.json not found")


def _strip_tone(syllable: str) -> str:
    nfd = unicodedata.normalize("NFD", syllable.lower().strip())
    out = []
    for ch in nfd:
        if unicodedata.category(ch) == "Mn":
            continue
        out.append(ch)
    s = "".join(out)
    s = s.replace("ü", "v").replace("u:", "v")
    # Also handle NFD decomposition where ü became u + combining diaeresis (stripped above):
    if "ü" in syllable.lower() or "\u0308" in nfd:
        # Re-normalize preserving ü -> v
        s2 = syllable.lower().strip()
        for src, dst in (
            ("ǖ", "v"), ("ǘ", "v"), ("ǚ", "v"), ("ǜ", "v"), ("ü", "v"),
            ("ā", "a"), ("á", "a"), ("ǎ", "a"), ("à", "a"),
            ("ē", "e"), ("é", "e"), ("ě", "e"), ("è", "e"),
            ("ī", "i"), ("í", "i"), ("ǐ", "i"), ("ì", "i"),
            ("ō", "o"), ("ó", "o"), ("ǒ", "o"), ("ò", "o"),
            ("ū", "u"), ("ú", "u"), ("ǔ", "u"), ("ù", "u"),
            ("ń", "n"), ("ň", "n"), ("ǹ", "n"), ("ḿ", "m"),
        ):
            s2 = s2.replace(src, dst)
        s = re.sub(r"[^a-z]", "", s2)
    else:
        s = re.sub(r"[^a-z]", "", s)
    return s


def _load_valid_syllables_and_mandarin(lex_path: Path) -> tuple[set[str], dict[str, str], dict[str, int]]:
    lex = json.loads(lex_path.read_text(encoding="utf-8"))
    valid_syllables: set[str] = set()
    best_char_py: dict[str, tuple[int, str]] = {}
    mandarin_words: dict[str, int] = {}
    for entry in lex["entries"]:
        w, py, freq = entry[0], entry[1], int(entry[2])
        for s in py.split():
            valid_syllables.add(s)
        if w not in mandarin_words or freq > mandarin_words[w]:
            mandarin_words[w] = freq
        if len(w) == 1:
            prev = best_char_py.get(w)
            if prev is None or freq > prev[0]:
                best_char_py[w] = (freq, py)
    return valid_syllables, {ch: py for ch, (_, py) in best_char_py.items()}, mandarin_words


def _load_unihan_readings(unihan_zip: Path, valid_syllables: set[str]) -> dict[str, list[str]]:
    raw: dict[str, dict[str, list[str]]] = {}
    with zipfile.ZipFile(unihan_zip) as zf:
        with zf.open("Unihan_Readings.txt") as f:
            for line in f:
                s = line.decode("utf-8")
                if not s or s.startswith("#"):
                    continue
                parts = s.strip().split("\t")
                if len(parts) < 3:
                    continue
                cp_str, field, val = parts[0], parts[1], parts[2]
                if field not in ("kTGHZ2013", "kXHC1983", "kMandarin", "kHanyuPinyin"):
                    continue
                cp = int(cp_str[2:], 16)
                ch = chr(cp)
                pys: list[str] = []
                for token in val.split():
                    if ":" in token:
                        token = token.split(":", 1)[1]
                    for sub in token.split(","):
                        sy = _strip_tone(sub)
                        if sy in valid_syllables and sy not in pys:
                            pys.append(sy)
                if pys:
                    raw.setdefault(ch, {})[field] = pys

    out: dict[str, list[str]] = {}
    for ch, fields in raw.items():
        ordered: list[str] = []
        for fname in ("kTGHZ2013", "kXHC1983", "kMandarin", "kHanyuPinyin"):
            for sy in fields.get(fname, []):
                if sy not in ordered:
                    ordered.append(sy)
        if ordered:
            out[ch] = ordered
    return out


def _char_readings(
    ch: str,
    mandarin_char_py: dict[str, str],
    unihan_readings: dict[str, list[str]],
    valid_syllables: set[str],
) -> list[str]:
    if ch in YUE_CHAR_READINGS:
        return [s for s in YUE_CHAR_READINGS[ch] if s in valid_syllables]
    if ch in mandarin_char_py and mandarin_char_py[ch] in valid_syllables:
        return [mandarin_char_py[ch]]
    if ch in unihan_readings:
        return [unihan_readings[ch][0]]
    return []


def _word_pinyins(
    word: str,
    explicit: str | None,
    mandarin_char_py: dict[str, str],
    unihan_readings: dict[str, list[str]],
    valid_syllables: set[str],
    max_variants: int = 4,
) -> list[str]:
    if explicit:
        parts = explicit.split()
        if len(parts) == len(word) and all(s in valid_syllables for s in parts):
            return [explicit]
        raise ValueError(f"Invalid explicit pinyin {explicit!r} for {word!r}")

    per_char: list[list[str]] = []
    for ch in word:
        r = _char_readings(ch, mandarin_char_py, unihan_readings, valid_syllables)
        if not r:
            return []
        # Expand Cantonese-characteristic polyphonic characters so both Jyutping-habit
        # (dei/hai/mou/tai/wan/bei/ga) and Mandarin-Unihan (di/die/xi/mao/wen/bi/jia) work.
        if ch in ("哋", "睇"):
            per_char.append(r[:3])
        elif ch in ("喺", "係", "冇", "嘅", "咁", "噉", "嚟", "搵", "揾", "偈", "㗎", "嗰", "呢", "啱", "瞓", "畀", "俾"):
            per_char.append(r[:2])
        else:
            per_char.append(r[:1])

    out: list[str] = []
    for combo in product(*per_char):
        py = " ".join(combo)
        if py not in out:
            out.append(py)
        if len(out) >= 6:
            break
    return out


def _normalize_hk_to_yue_simp(text: str, opencc_bin: Path, opencc_share: Path) -> str:
    for k, v in PROTECT_GLYPHS.items():
        text = text.replace(k, v)
    simp = subprocess.check_output(
        [str(opencc_bin), "-c", str(opencc_share / "hk2s.json")],
        input=text.encode("utf-8"),
    ).decode("utf-8")
    for k, v in UNPROTECT_GLYPHS.items():
        simp = simp.replace(k, v)
    return simp


def _mine_corpus_phrases(
    corpus_dir: Path,
    mandarin_words: dict[str, int],
    opencc_bin: Path,
    opencc_share: Path,
    max_phrases: int = 4500,
) -> list[tuple[str, int]]:
    sources = [
        (corpus_dir / "yue_permissive.txt", 3),
        (corpus_dir / "hplt3_yue_cc0.txt", 3),
        (corpus_dir / "bouquet_yue_ccby.txt", 3),
        (corpus_dir / "common_voice_22_yue_cc0.txt", 3),
        (corpus_dir / "fineweb2_yue_odcby.txt", 2),
    ]
    c1: Counter[str] = Counter()
    ng: Counter[str] = Counter()
    all_weighted_segs: list[tuple[list[str], int]] = []

    for path, weight in sources:
        if not path.is_file():
            continue
        raw = path.read_text(encoding="utf-8", errors="ignore")
        simp = _normalize_hk_to_yue_simp(raw, opencc_bin, opencc_share)
        segs = CJK_SEG_RE.findall(simp)
        all_weighted_segs.append((segs, weight))
        for s in segs:
            L = len(s)
            for ch in s:
                c1[ch] += weight
            for n in (2, 3, 4):
                for i in range(L - n + 1):
                    ng[s[i : i + n]] += weight

    total_chars = sum(c1.values())
    if total_chars == 0:
        return []

    def _is_valid_cand(w: str, cnt: int) -> bool:
        if cnt < 24:
            return False
        if w[0] in FORBID_START or w[-1] in FORBID_END:
            return False
        if "嘅" in w:
            return False
        if any(ns in w for ns in NOISE_SUBSTRINGS):
            return False
        has_marker = any(ch in YUE_MARKERS for ch in w)
        if not has_marker:
            # Require non-marker phrases to be genuinely new to Mandarin or rare in Mandarin
            # AND frequent in spoken Cantonese.
            if mandarin_words.get(w, 0) >= 80:
                return False
            if cnt < 60:
                return False
        # Skip if already strong in Mandarin (e.g. generic Mandarin words like 政府, 香港, 问题)
        if mandarin_words.get(w, 0) >= 500:
            return False
        return True

    cands = {w: cnt for w, cnt in ng.items() if _is_valid_cand(w, cnt)}
    left_nb: dict[str, Counter[str]] = {}
    right_nb: dict[str, Counter[str]] = {}

    for segs, weight in all_weighted_segs:
        for s in segs:
            L = len(s)
            for n in (2, 3, 4):
                for i in range(L - n + 1):
                    w = s[i : i + n]
                    if w in cands:
                        lc = s[i - 1] if i > 0 else "^"
                        rc = s[i + n] if i + n < L else "$"
                        left_nb.setdefault(w, Counter())[lc] += weight
                        right_nb.setdefault(w, Counter())[rc] += weight

    def entropy(counter: Counter[str]) -> float:
        tot = sum(counter.values())
        if tot <= 1:
            return 0.0
        return -sum((v / tot) * math.log(v / tot) for v in counter.values())

    def min_pmi(w: str, cnt: int) -> float:
        pw = cnt / total_chars
        best = 999.0
        for k in range(1, len(w)):
            l, r = w[:k], w[k:]
            pl = (c1[l] if len(l) == 1 else ng[l]) / total_chars
            pr = (c1[r] if len(r) == 1 else ng[r]) / total_chars
            if pl > 0 and pr > 0:
                pmi = math.log(pw / (pl * pr))
                if pmi < best:
                    best = pmi
        return best

    kept: list[tuple[int, str]] = []
    for w, cnt in cands.items():
        le = entropy(left_nb[w])
        re_ = entropy(right_nb[w])
        me = min(le, re_)
        pmi = min_pmi(w, cnt)
        has_marker = any(ch in YUE_MARKERS for ch in w)
        if len(w) == 2:
            ok = (me >= 1.4 and pmi >= 2.6) or (has_marker and cnt >= 60 and me >= 1.1 and pmi >= 2.0)
        elif len(w) == 3:
            ok = (me >= 1.3 and pmi >= 3.0) or (has_marker and cnt >= 45 and me >= 1.0 and pmi >= 2.4)
        else:
            ok = (me >= 1.1 and pmi >= 3.4) or (has_marker and cnt >= 36 and me >= 0.9 and pmi >= 2.8)
        if ok:
            kept.append((cnt, w))

    kept.sort(key=lambda x: (-x[0], x[1]))
    kept = kept[:max_phrases]
    if not kept:
        return []

    max_cnt = kept[0][0]
    out: list[tuple[str, int]] = []
    for cnt, w in kept:
        # Calibrate mined phrases into [80, 5200] via sublinear log/power scaling so core
        # curated phrases sit cleanly at [4000, 9500] and mined phrases stay smooth & non-disruptive.
        norm = cnt / max_cnt
        wt = max(80, min(5200, int(round(80 + 5120 * (norm ** 0.55)))))
        out.append((w, wt))
    return out


def build_yue_dict(
    unihan_zip: Path = DEFAULT_UNIHAN,
    lexicon_path: Path = DEFAULT_LEXICON,
    corpus_dir: Path = DEFAULT_CORPUS_DIR,
    out_path: Path = DEFAULT_OUT,
    version: str = "2026-12-04",
) -> dict[str, int]:
    opencc_bin, opencc_share = _find_opencc()
    valid_syllables, mandarin_char_py, mandarin_words = _load_valid_syllables_and_mandarin(lexicon_path)
    unihan_readings = _load_unihan_readings(unihan_zip, valid_syllables)

    entries: dict[tuple[str, str], int] = {}

    def _add(w: str, py: str, wt: int) -> None:
        k = (w, py)
        if k not in entries or wt > entries[k]:
            entries[k] = wt

    # 1. Core Cantonese single characters
    for ch, py, wt in CORE_SINGLE_CHARS:
        assert py in valid_syllables, f"Invalid syllable {py!r} for {ch!r}"
        _add(ch, py, wt)

    # 2. Curated core everyday Cantonese phrases
    for w, explicit_py, wt in CORE_PHRASES:
        pys = _word_pinyins(w, explicit_py, mandarin_char_py, unihan_readings, valid_syllables)
        assert pys, f"Could not resolve pinyin for curated phrase {w!r}"
        for idx, py in enumerate(pys):
            # Secondary alternative reading gets 85% weight so primary stays cleanly prioritized.
            _add(w, py, wt if idx == 0 else max(100, int(wt * 0.85)))

    # 3. Mined strictly-permissive Cantonese corpus phrases
    mined = _mine_corpus_phrases(corpus_dir, mandarin_words, opencc_bin, opencc_share)
    mined_added = 0
    for w, wt in mined:
        pys = _word_pinyins(w, None, mandarin_char_py, unihan_readings, valid_syllables)
        if not pys:
            continue
        for idx, py in enumerate(pys):
            _add(w, py, wt if idx == 0 else max(60, int(wt * 0.85)))
        mined_added += 1

    # Sort deterministically: weight desc, word asc, py asc
    rows = sorted(entries.items(), key=lambda kv: (-kv[1], kv[0][0], kv[0][1]))

    # Final strict validation: every single syllable must be in valid_syllables
    for (w, py), _ in rows:
        parts = py.split()
        if len(parts) != len(w):
            raise ValueError(f"Length mismatch: {w!r} vs {py!r}")
        for s in parts:
            if s not in valid_syllables:
                raise ValueError(f"Non-standard Mandarin syllable {s!r} in {w!r} ({py!r})")

    header = [
        "# Rime dictionary",
        "# encoding: utf-8",
        "# Songyan Pinyin Optional Cantonese Lexicon (GPL-3.0-only).",
        "# Built cleanly from Unihan (Unicode-3.0) + strictly-permissive Cantonese corpora (HKCanCor CC-BY-4.0,",
        "# Common Voice 22.0 yue/zh-HK CC0-1.0, Cantonese Parallel CC0-1.0, HPLT 3.0 CC0-1.0, BOUQuET CC-BY-4.0, FineWeb-2 ODC-By-1.0).",
        "---",
        "name: songyan_yue",
        f'version: "{version}"',
        "sort: by_weight",
        "use_preset_vocabulary: false",
        "...",
        "",
    ]
    body = [f"{w}\t{py}\t{wt}" for (w, py), wt in rows]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(header + body) + "\n", encoding="utf-8")

    return {
        "total_entries": len(rows),
        "unique_words": len({w for (w, _), _ in rows}),
        "core_single_chars": len(CORE_SINGLE_CHARS),
        "core_phrases": len(CORE_PHRASES),
        "mined_phrases": mined_added,
        "bytes": out_path.stat().st_size,
    }


def main() -> None:
    p = argparse.ArgumentParser(description="Build schema/dicts/songyan_yue.dict.yaml")
    p.add_argument("--unihan", type=Path, default=DEFAULT_UNIHAN)
    p.add_argument("--lexicon", type=Path, default=DEFAULT_LEXICON)
    p.add_argument("--corpus-dir", type=Path, default=DEFAULT_CORPUS_DIR)
    p.add_argument("--out", type=Path, default=DEFAULT_OUT)
    p.add_argument("--version", default="2026-12-04")
    args = p.parse_args()
    stats = build_yue_dict(args.unihan, args.lexicon, args.corpus_dir, args.out, args.version)
    print(json.dumps(stats, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
