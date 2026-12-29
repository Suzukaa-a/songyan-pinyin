"""
Build `schema/lua/songyan_csw_words.lua` — the pinyin-collision-filtered English
vocabulary + Mandarin/Jyutping syllable tables consumed by `lua_translator@*songyan_csw`
to enable one-breath continuous Chinese+English code-switching (CSW) sentence composition
(e.g. `woyonggithubkandocker` -> `我用GitHub看Docker`, `hebeilatte` -> `喝杯latte`,
`zhegebugzenmexiu` -> `这个bug怎么修`, `yonggitpull` -> `用git pull`,
`ngojunggithubtaidocker` -> `我用GitHub睇Docker`).

Design & Safety Guarantees:
  1. 100% existing in-repo licensed data ONLY:
       - `schema/dicts/songyan_en.dict.yaml` (Apache-2.0 AOSP LatinIME + Songyan supplement)
       - `schema/dicts/songyan_en_hotwords.dict.yaml` (GPL-3.0-only clean-room hotwords)
       - `schema/dicts/songyan_jyutping_chars.dict.yaml` (Unihan Unicode-3.0 + CC-BY-4.0)
       - Zero external or unlicensed datasets.
  2. 100% CompactSchemaAdapter (9/14/18-key) Compatibility:
       - Keeps `songyan_pinyin.table.bin` and `songyan_jyutping.table.bin` strictly free
         of English tokens so `primary_table`'s syllabary stays ~418 pure canonical
         Mandarin syllables (passing `isCanonicalPinyinDomainAllowingBenignExtras`,
         `tokenAliasLimit = 4096`, and `foldSpellingLimit = 500_000` with >100x headroom).
  3. Strict Zero-Hijack Collision Filtering & Zero-GC-Overhead Flat Buckets:
       - Drops 1-2 letter tokens, valid Mandarin syllables, 2-syllable Mandarin splits,
         real Mandarin dictionary words, and high-frequency Double Pinyin collisions.
       - Stores 3-char prefix buckets as flat newline-delimited Lua strings (zero inner
         tables -> minimal Lua GC pressure and sub-millisecond query latency).
       - `songyan_csw.lua` dynamically skips any word matching a syllable of the active
         language (`syls[code]`) so `git` works in Mandarin without colliding in Jyutping.

Usage:
  python3 builder/build_csw_en_dict.py
"""
from __future__ import annotations

import argparse
import json
import math
import re
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_EN_DICT = ROOT / "schema/dicts/songyan_en.dict.yaml"
DEFAULT_EN_HOTWORDS = ROOT / "schema/dicts/songyan_en_hotwords.dict.yaml"
DEFAULT_JP_DICT = ROOT / "schema/dicts/songyan_jyutping_chars.dict.yaml"
DEFAULT_ZH_LEXICON = ROOT / ".local/v4_lexicon_standard.json"
DEFAULT_OUT = ROOT / "schema/lua/songyan_csw_words.lua"
# Leave room for mobile and file-format names without displacing everyday words.
DEFAULT_MAX_ENTRIES = 6_032

PURE_LOWER_ALPHA_RE = re.compile(r"^[a-z]{3,24}$")

# Complete canonical Mandarin pinyin syllable table (including v/ue variants and nasal interjections)
# so collision filtering stays strictly reproducible even without `.local/v4_lexicon_standard.json`.
CANONICAL_MANDARIN_SYLLABLES: frozenset[str] = frozenset({
    "a", "ai", "an", "ang", "ao",
    "ba", "bai", "ban", "bang", "bao", "bei", "ben", "beng", "bi", "bian", "biao", "bie", "bin", "bing", "bo", "bu",
    "ca", "cai", "can", "cang", "cao", "ce", "cen", "ceng", "cha", "chai", "chan", "chang", "chao", "che", "chen",
    "cheng", "chi", "chong", "chou", "chu", "chua", "chuai", "chuan", "chuang", "chui", "chun", "chuo", "ci", "cong",
    "cou", "cu", "cuan", "cui", "cun", "cuo",
    "da", "dai", "dan", "dang", "dao", "de", "dei", "den", "deng", "di", "dia", "dian", "diao", "die", "ding", "diu",
    "dong", "dou", "du", "duan", "dui", "dun", "duo",
    "e", "ei", "en", "eng", "er",
    "fa", "fan", "fang", "fei", "fen", "feng", "fiao", "fo", "fou", "fu",
    "ga", "gai", "gan", "gang", "gao", "ge", "gei", "gen", "geng", "gong", "gou", "gu", "gua", "guai", "guan",
    "guang", "gui", "gun", "guo",
    "ha", "hai", "han", "hang", "hao", "he", "hei", "hen", "heng", "hm", "hng", "hong", "hou", "hu", "hua", "huai",
    "huan", "huang", "hui", "hun", "huo",
    "ji", "jia", "jian", "jiang", "jiao", "jie", "jin", "jing", "jiong", "jiu", "ju", "juan", "jue", "jun",
    "ka", "kai", "kan", "kang", "kao", "ke", "kei", "ken", "keng", "kong", "kou", "ku", "kua", "kuai", "kuan",
    "kuang", "kui", "kun", "kuo",
    "la", "lai", "lan", "lang", "lao", "le", "lei", "leng", "li", "lia", "lian", "liang", "liao", "lie", "lin",
    "ling", "liu", "lo", "long", "lou", "lu", "luan", "lue", "lun", "luo", "lv", "lve",
    "m", "ma", "mai", "man", "mang", "mao", "me", "mei", "men", "meng", "mi", "mian", "miao", "mie", "min", "ming",
    "miu", "mo", "mou", "mu",
    "n", "na", "nai", "nan", "nang", "nao", "ne", "nei", "nen", "neng", "ng", "ni", "nian", "niang", "niao", "nie",
    "nin", "ning", "niu", "nong", "nou", "nu", "nuan", "nue", "nun", "nuo", "nv", "nve",
    "o", "ou",
    "pa", "pai", "pan", "pang", "pao", "pei", "pen", "peng", "pi", "pian", "piao", "pie", "pin", "ping", "po", "pou",
    "pu",
    "qi", "qia", "qian", "qiang", "qiao", "qie", "qin", "qing", "qiong", "qiu", "qu", "quan", "que", "qun",
    "ran", "rang", "rao", "re", "ren", "reng", "ri", "rong", "rou", "ru", "rua", "ruan", "rui", "run", "ruo",
    "sa", "sai", "san", "sang", "sao", "se", "sei", "sen", "seng", "sha", "shai", "shan", "shang", "shao", "she",
    "shei", "shen", "sheng", "shi", "shou", "shu", "shua", "shuai", "shuan", "shuang", "shui", "shun", "shuo", "si",
    "song", "sou", "su", "suan", "sui", "sun", "suo",
    "ta", "tai", "tan", "tang", "tao", "te", "tei", "teng", "ti", "tian", "tiao", "tie", "ting", "tong", "tou", "tu",
    "tuan", "tui", "tun", "tuo",
    "wa", "wai", "wan", "wang", "wei", "wen", "weng", "wo", "wu",
    "xi", "xia", "xian", "xiang", "xiao", "xie", "xin", "xing", "xiong", "xiu", "xu", "xuan", "xue", "xun",
    "ya", "yan", "yang", "yao", "ye", "yi", "yin", "ying", "yo", "yong", "you", "yu", "yuan", "yue", "yun",
    "za", "zai", "zan", "zang", "zao", "ze", "zei", "zen", "zeng", "zha", "zhai", "zhan", "zhang", "zhao", "zhe",
    "zhei", "zhen", "zheng", "zhi", "zhong", "zhou", "zhu", "zhua", "zhuai", "zhuan", "zhuang", "zhui", "zhun",
    "zhuo", "zi", "zong", "zou", "zu", "zuan", "zui", "zun", "zuo",
})

# Static fallback blocklist for common romanized Chinese words/cities/brands and
# high-frequency Double Pinyin 4-letter collisions (in case `.local/v4_lexicon_standard.json`
# is not present during CI regeneration).
STATIC_COLLISION_BLOCKLIST: frozenset[str] = frozenset({
    "alibaba", "baidu", "beijing", "bilibili", "changsha", "chengdu", "china", "chongqing",
    "dalian", "douyin", "fuzhou", "guangzhou", "hangzhou", "hefei", "hongkong", "huawei",
    "keyi", "kunming", "macau", "meiyou", "nanjing", "pinyin", "qingdao", "renmen", "renmin",
    "ruhe", "shanghai", "shenzhen", "suzhou", "taiwan", "taobao", "tianjin", "weixin", "women",
    "wuhan", "xiamen", "xiaomi", "xiaohongshu", "zhengzhou", "zhihu", "zhongguo",
    # High-frequency Flypy / Ziranma / MSPY 4-letter collisions
    "bull", "cell", "dave", "dome", "gold", "held", "hole", "huge", "keys", "link",
    "made", "pole", "puts", "ride", "rule", "side", "sunk", "wool",
})

# Bare nasal interjections excluded from 2-syllable Mandarin collision checks and
# CSW boundary segmentation so words like `main` (`mai+n`) or `npu` (`n+pu`) are not
# misclassified as 2-syllable Mandarin words.
NASAL_INTERJECTIONS: frozenset[str] = frozenset({"m", "n", "ng", "hm", "hng"})

# Mathematically collision-audited 2-letter CSW tech/daily acronyms:
# None are valid Mandarin syllables or Mandarin syllable prefixes, and `songyan_csw.lua`
# restricts 2-letter matching to non-Double-Pinyin inputs that cannot be segmented as
# pure Chinese (or pure Chinese + trailing initial) and are not active language syllables.
TWO_LETTER_CSW_WORDS: list[tuple[str, str, int]] = [
    ("UI", "ui", 250),
    ("OK", "ok", 250),
    ("PR", "pr", 240),
    ("UX", "ux", 240),
    ("OS", "os", 240),
    ("QA", "qa", 235),
    ("VR", "vr", 235),
    ("VS", "vs", 235),
    ("TV", "tv", 235),
    ("IO", "io", 230),
    ("VM", "vm", 230),
    ("UV", "uv", 230),
]

# Minimal allowlist of ultra-high-value CSW acronyms/terms whose 2-syllable Mandarin split
# (`a+pi`, `ce+o`, `de+mo`, `pu+a`, `si+ri`) is not a real everyday Chinese word.
TWO_SYLLABLE_ALLOWLIST: frozenset[str] = frozenset({"api", "ceo", "demo", "pua", "siri"})

# Explicit allowlist for 3-letter CSW essentials (`bug`, `fix`, `log`, `git`), while generic
# English 3-letter words like `key`/`buy`/`did`/`red`/`and` stay excluded.
THREE_LETTER_ABBREV_ALLOWLIST: frozenset[str] = frozenset({"bug", "fix", "log", "git"})

# High-value dev terms that happen to match a Jyutping syllable (`git` = 結/吉);
# `songyan_csw.lua` dynamically skips `syls[code]` on Jyutping so Mandarin gets `git`
# cleanly while Cantonese never collides.
JP_SYLLABLE_ALLOWLIST: frozenset[str] = frozenset({"git"})

MANDARIN_INITIALS: frozenset[str] = frozenset("bpmfdtnlgkhjqxzcsrwyaeo")

# Curated high-priority CSW terms guaranteed to survive truncation if collision-free.
PRIORITY_CSW_CODES: frozenset[str] = frozenset({
    "github", "gitlab", "docker", "python", "latte", "coffee", "meeting", "email", "wifi",
    "iphone", "ipad", "macbook", "android", "ios", "macos", "linux", "ubuntu", "windows",
    "vscode", "xcode", "claude", "gemini", "openai", "chatgpt", "deepseek", "qwen", "llama",
    "gpt", "llm", "api", "sdk", "json", "yaml", "toml", "xml", "csv", "sql", "http", "https",
    "url", "pdf", "ppt", "excel", "word", "zoom", "slack", "figma", "notion", "obsidian",
    "bug", "fix", "git", "pull", "push", "diff", "commit", "branch", "merge", "rebase", "deploy", "server", "client", "debug",
    "script", "code", "app", "apk", "blog", "vlog", "podcast", "schedule", "homework",
    "deadline", "feedback", "review", "interview", "offer", "intern", "bonus", "kpi", "okr",
    "ceo", "cto", "cfo", "coo", "ops", "sre", "gpu", "cpu", "npu", "tpu", "ram", "rom",
    "ssd", "hdd", "usb", "hdmi", "bluetooth", "airpods", "starbucks", "uber", "tesla",
    "netflix", "youtube", "spotify", "twitter", "reddit", "discord", "telegram", "whatsapp",
    "instagram", "tiktok", "wechat", "alipay", "google", "apple", "microsoft", "nvidia",
    "amd", "intel", "chrome", "safari", "firefox", "kubernetes", "pytorch", "tensorflow",
    "vllm", "onnx", "triton", "lora", "huggingface", "colab", "langchain", "jupyter",
    "arxiv", "markdown", "fastapi", "webrtc", "websocket", "protobuf", "duckdb", "terraform",
    "grafana", "devops", "mlops", "testflight", "pytest", "kotlin", "swift", "swiftui",
    "rust", "golang", "java", "javascript", "typescript", "react", "vue", "flutter",
    "graphql", "grpc", "wasm", "gradle", "cmake", "bazel", "nginx", "redis", "mysql",
    "sqlite", "postgres", "postgresql", "mongodb", "cloudflare", "vercel", "supabase",
    "firebase", "oauth", "jwt", "ssh", "ssl", "tls", "vpn", "dns", "tcp", "udp", "cli",
    "aws", "gcp", "ime", "mcp", "rag", "lgtm", "rfc", "prd", "fyi", "eod", "tldr",
    "hotfix", "todo", "wip", "config", "async", "await", "refactor", "monorepo", "mmap",
    "latency", "benchmark", "agent", "token", "prompt", "plugin", "widget", "layout",
    "theme", "font", "padding", "margin", "border", "pixel", "retina", "dark", "light",
    "sync", "backup", "cache", "proxy", "router", "switch", "kernel", "driver", "shell",
    "terminal", "console", "cursor", "copilots", "copilot", "songyan", "rime", "opencc",
    "hello", "thanks", "please", "sorry", "bye", "nice", "cool", "good", "best", "check",
    "update", "upgrade", "install", "download", "upload", "login", "logout", "signup",
    "account", "password", "profile", "setting", "settings", "keyboard", "screen", "camera",
    "video", "audio", "music", "movie", "photo", "album", "file", "folder", "link",
    "share", "copy", "paste", "undo", "redo", "search", "filter", "sort", "list", "table",
    "chart", "graph", "slide", "slides", "sheet", "sheets", "doc", "docs", "note", "notes",
    "task", "issue", "ticket", "sprint", "release", "version", "build", "test", "tests",
    "pass", "fail", "error", "warning", "crash", "freeze", "lag", "slow", "fast",
    "online", "offline", "remote", "local", "cloud", "edge", "mobile", "desktop", "web",
    "email", "inbox", "spam", "draft", "reply", "forward", "attach", "calendar", "event",
    "team", "group", "member", "owner", "admin", "user", "guest", "role", "access",
    "party", "dinner", "lunch", "brunch", "espresso", "americano", "mocha", "matcha",
    "pizza", "burger", "salad", "sushi", "steak", "pasta", "cake", "cookie", "donut",
    "hotel", "flight", "airbnb", "visa", "passport", "subway", "metro", "taxi", "gym",
    "yoga", "music", "concert", "festival", "weekend", "holiday", "vacation", "trip",
    # 2024-2026 everyday tech, AI, & netizen CSW essentials
    "rednote", "ddl", "cdn", "demo", "siri", "dify", "jira", "compose", "stripe",
    "playwright", "pnpm", "npm", "conda", "ffmpeg", "nvim", "zsh", "trae", "windsurf",
    "manus", "notebooklm", "coze", "sglang", "unsloth", "mlflow", "perplexity",
    "gguf", "mlx", "nextjs", "tailwind", "steam", "dock", "pua", "open",
    # Core developer / systems / ML terms guaranteed to survive truncation
    "main", "css", "html", "dev", "prod", "spec", "lint", "mock", "stub", "hook",
    "pipe", "pool", "lock", "fork", "join", "kill", "curl", "grep", "pack", "helm",
    "yarn", "vite", "next", "bash", "sudo", "eval", "loss", "norm", "beam", "embed",
    "vocab", "patch", "query", "route", "stack", "stage", "state", "store", "style",
    "trace", "track", "train", "watch", "write", "retry", "timeout", "fallback",
    "rollback", "cluster", "worker", "queue", "stream", "batch", "chunk", "frame",
    "layer", "model", "weight", "tensor", "matrix", "vector", "metal", "vulkan",
    "flash", "quant", "prune", "decode", "metric", "score", "logit", "softmax",
    "adb", "ndk", "jni", "abi", "fps", "qps", "svg", "png", "jpg", "gif", "ipa",
    "zip", "tar", "exe", "iso", "img", "env", "src", "lib", "pkg", "tmp", "vim",
    "bun", "rpc", "sla", "eta", "faq", "tbd",
})


@lru_cache(maxsize=1024)
def _encode_flypy(s: str) -> str:
    s = re.sub(r"^([aoe])(ng)?$", r"\1\1\2", s)
    for pat, rep in (
        (r"iu$", "Q"), (r"(.)ei$", r"\1W"), (r"uan$", "R"), (r"[uv]e$", "T"),
        (r"un$", "Y"), (r"^sh", "U"), (r"^ch", "I"), (r"^zh", "V"),
        (r"uo$", "O"), (r"ie$", "P"), (r"i?ong$", "S"), (r"ing$|uai$", "K"),
        (r"(.)ai$", r"\1D"), (r"(.)en$", r"\1F"), (r"(.)eng$", r"\1G"),
        (r"[iu]ang$", "L"), (r"(.)ang$", r"\1H"), (r"ian$", "M"),
        (r"(.)an$", r"\1J"), (r"(.)ou$", r"\1Z"), (r"[iu]a$", "X"),
        (r"iao$", "N"), (r"(.)ao$", r"\1C"), (r"ui$", "V"), (r"in$", "B"),
    ):
        s = re.sub(pat, rep, s)
    return s.lower()


@lru_cache(maxsize=1024)
def _encode_zrm(s: str) -> str:
    s = re.sub(r"^([aoe])(ng)?$", r"\1\1\2", s)
    for pat, rep in (
        (r"iu$", "Q"), (r"[iu]a$", "W"), (r"[uv]an$", "R"), (r"[uv]e$", "T"),
        (r"ing$|uai$", "Y"), (r"^sh", "U"), (r"^ch", "I"), (r"^zh", "V"),
        (r"uo$", "O"), (r"[uv]n$", "P"), (r"i?ong$", "S"), (r"[iu]ang$", "D"),
        (r"(.)en$", r"\1F"), (r"(.)eng$", r"\1G"), (r"(.)ang$", r"\1H"),
        (r"ian$", "M"), (r"(.)an$", r"\1J"), (r"iao$", "C"), (r"(.)ao$", r"\1K"),
        (r"(.)ai$", r"\1L"), (r"(.)ei$", r"\1Z"), (r"ie$", "X"), (r"ui$", "V"),
        (r"(.)ou$", r"\1B"), (r"in$", "N"),
    ):
        s = re.sub(pat, rep, s)
    return s.lower()


@lru_cache(maxsize=1024)
def _encode_mspy(s: str) -> str:
    s = re.sub(r"^([aoe].*)$", r"O\1", s)
    for pat, rep in (
        (r"iu$", "Q"), (r"[iu]a$", "W"), (r"er$|uan$", "R"), (r"ue$", "T"),
        (r"ve$", "V"), (r"uai$|v$", "Y"), (r"^sh", "U"), (r"^ch", "I"),
        (r"^zh", "V"), (r"uo$", "O"), (r"un$", "P"), (r"i?ong$", "S"),
        (r"[iu]ang$", "D"), (r"(.)en$", r"\1F"), (r"(.)eng$", r"\1G"),
        (r"(.)ang$", r"\1H"), (r"ian$", "M"), (r"(.)an$", r"\1J"),
        (r"iao$", "C"), (r"(.)ao$", r"\1K"), (r"(.)ai$", r"\1L"),
        (r"ing$", ";"), (r"(.)ei$", r"\1Z"), (r"ie$", "X"), (r"ui$", "V"),
        (r"(.)ou$", r"\1B"), (r"in$", "N"),
    ):
        s = re.sub(pat, rep, s)
    return s.lower()


def _parse_rime_dict(path: Path) -> list[tuple[str, str, int]]:
    if not path.is_file():
        return []
    rows: list[tuple[str, str, int]] = []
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
        if len(parts) < 2:
            continue
        word = parts[0].strip()
        code = parts[1].strip()
        wt = int(parts[2].strip()) if len(parts) >= 3 and parts[2].strip().isdigit() else 1
        rows.append((word, code, wt))
    return rows


def _is_two_mandarin_syllables(code: str, syls: set[str]) -> bool:
    for i in range(1, len(code)):
        if code[:i] in syls and code[i:] in syls:
            return True
    return False


def _load_collision_tables(
    zh_lexicon_path: Path | None,
    jp_dict_path: Path | None,
) -> tuple[set[str], set[str], set[str], set[str]]:
    """Return (mandarin_syls, zh_word_codes, dp_collision_codes, jp_collision_codes)."""
    mandarin_syls = set(CANONICAL_MANDARIN_SYLLABLES)
    zh_word_codes: set[str] = set(STATIC_COLLISION_BLOCKLIST)
    dp_collision_codes: set[str] = set()
    jp_collision_codes: set[str] = set()

    if zh_lexicon_path is not None and zh_lexicon_path.is_file():
        lex = json.loads(zh_lexicon_path.read_text(encoding="utf-8"))
        for row in lex["entries"]:
            w, py, raw_f = row[0], row[1], row[2]
            syls = py.split()
            if len(syls) == 1:
                mandarin_syls.add(syls[0])
                continue
            joined = "".join(syls)
            # Block real multi-syllable Mandarin dictionary words from English hijack.
            if raw_f >= 100 and PURE_LOWER_ALPHA_RE.match(joined):
                zh_word_codes.add(joined)
            # Block frequent 2-4 char words encoded in Flypy / Ziranma / MSPY double pinyin.
            if raw_f >= 2000 and 2 <= len(syls) <= 4:
                for enc in (_encode_flypy, _encode_zrm, _encode_mspy):
                    dp = "".join(enc(s) for s in syls)
                    if PURE_LOWER_ALPHA_RE.match(dp):
                        dp_collision_codes.add(dp)

    if jp_dict_path is not None and jp_dict_path.is_file():
        for _, code, wt in _parse_rime_dict(jp_dict_path):
            sp = code.split()
            if len(sp) == 1:
                jp_collision_codes.add(sp[0])
            elif wt >= 20000:
                joined = "".join(sp)
                if PURE_LOWER_ALPHA_RE.match(joined):
                    jp_collision_codes.add(joined)

    return mandarin_syls, zh_word_codes, dp_collision_codes, jp_collision_codes


def _scale_csw_weight(en_weight: int) -> int:
    """Compress songyan_en linear weight into [30, 300] so CSW sentences compose cleanly
    while remaining safely below genuine Chinese multi-char words in Double Pinyin."""
    scaled = int(round(30 + 48.0 * math.log10(max(10, en_weight))))
    return max(30, min(300, scaled))


def build_csw_entries(
    en_dict_path: Path = DEFAULT_EN_DICT,
    en_hotwords_path: Path = DEFAULT_EN_HOTWORDS,
    jp_dict_path: Path | None = DEFAULT_JP_DICT,
    zh_lexicon_path: Path | None = DEFAULT_ZH_LEXICON,
    max_entries: int = DEFAULT_MAX_ENTRIES,
    min_en_weight: int = 250,
) -> tuple[list[tuple[str, str, int]], dict[str, int]]:
    mandarin_syls, zh_word_codes, dp_collisions, jp_collisions = _load_collision_tables(
        zh_lexicon_path, jp_dict_path
    )

    # Merge songyan_en + songyan_en_hotwords, keeping highest-weight canonical casing per code.
    candidates: dict[str, tuple[str, int, bool]] = {}  # code -> (display, wt, is_hotword)
    for is_hw, path in ((False, en_dict_path), (True, en_hotwords_path)):
        for display, code, wt in _parse_rime_dict(path):
            # Keep only pure ASCII display tokens so alphanumeric aliases like k8s/OAuth2 stay
            # in table_translator@songyan_en and never emit non-alpha codes into the prism.
            if not PURE_LOWER_ALPHA_RE.match(code):
                continue
            if not display.isascii() or not display.isalpha():
                continue
            prev = candidates.get(code)
            if prev is None or wt > prev[1] or (is_hw and not prev[2]):
                candidates[code] = (display, max(wt, prev[1] if prev else 0), is_hw or (prev[2] if prev else False))

    stats = {
        "input_candidates": len(candidates),
        "dropped_zh_1syl": 0,
        "dropped_zh_2syl": 0,
        "dropped_zh_3letter_abbrev": 0,
        "dropped_zh_word": 0,
        "dropped_dp_collision": 0,
        "dropped_jp_collision": 0,
        "dropped_low_freq": 0,
    }

    mandarin_no_nasal = mandarin_syls - NASAL_INTERJECTIONS
    safe: list[tuple[str, str, int, int, bool]] = []
    for code, (display, wt, is_hw) in candidates.items():
        if code in mandarin_syls:
            stats["dropped_zh_1syl"] += 1
            continue
        if code in jp_collisions and code not in JP_SYLLABLE_ALLOWLIST:
            stats["dropped_jp_collision"] += 1
            continue
        if code in dp_collisions:
            stats["dropped_dp_collision"] += 1
            continue
        if code in zh_word_codes:
            stats["dropped_zh_word"] += 1
            continue
        if code not in TWO_SYLLABLE_ALLOWLIST and _is_two_mandarin_syllables(code, mandarin_no_nasal):
            stats["dropped_zh_2syl"] += 1
            continue
        if (
            len(code) == 3
            and code not in THREE_LETTER_ABBREV_ALLOWLIST
            and code not in TWO_SYLLABLE_ALLOWLIST
            and code[:2] in mandarin_syls
            and code[2] in MANDARIN_INITIALS
        ):
            stats["dropped_zh_3letter_abbrev"] += 1
            continue

        is_priority = is_hw or code in PRIORITY_CSW_CODES
        if not is_priority and wt < min_en_weight:
            stats["dropped_low_freq"] += 1
            continue
        safe.append((display, code, wt, _scale_csw_weight(wt), is_priority))

    # Keep all collision-free priority/hotword entries plus the highest-frequency general words up to max_entries.
    priority_rows = [r for r in safe if r[4]]
    general_rows = [r for r in safe if not r[4]]
    priority_rows.sort(key=lambda r: (-r[2], r[1], r[0]))
    general_rows.sort(key=lambda r: (-r[2], r[1], r[0]))

    keep_general = max(0, max_entries - len(priority_rows))
    selected = priority_rows + general_rows[:keep_general]
    selected.sort(key=lambda r: (-r[3], -r[2], r[1], r[0]))

    # Emit (display, code, csw_weight, is_priority) tuples for Lua module generation.
    rows = [(display, code, csw_w, is_prio) for display, code, _, csw_w, is_prio in selected]
    stats["kept"] = len(rows)
    stats["priority_kept"] = len(priority_rows)
    return rows, stats


def _collect_syllable_tables(
    jp_dict_path: Path | None,
) -> tuple[list[str], list[str], list[str], list[str], list[str]]:
    # Exclude bare nasal interjections (`m`, `n`, `ng`, `hm`, `hng`) from CSW boundary
    # segmentation so words like `team` (`te+a+m`), `note` (`n+o+te`), `camera` (`ca+m+er+a`)
    # are never misclassified as pure Mandarin syllable chains.
    mandarin_set = (CANONICAL_MANDARIN_SYLLABLES - NASAL_INTERJECTIONS) | {
        "lue", "nue", "jv", "qv", "xv", "yv"
    }
    mandarin = sorted(mandarin_set)

    # Exact 2-character Double Pinyin code sets matching `songyan_algebra.yaml` so CSW
    # validates Double Pinyin Chinese gaps accurately instead of relying on `len % 2 == 0`.
    dp_base_syls = CANONICAL_MANDARIN_SYLLABLES - NASAL_INTERJECTIONS
    flypy: set[str] = set()
    zrm: set[str] = set()
    mspy: set[str] = set()
    for s in dp_base_syls:
        fc = _encode_flypy(s)
        if len(fc) == 2:
            flypy.add(fc)
        zc = _encode_zrm(s)
        if len(zc) == 2:
            zrm.add(zc)
        mc = _encode_mspy(s)
        if len(mc) == 2:
            mspy.add(mc)
        if s in ("ju", "qu", "xu", "yu"):
            flypy.add(s[0] + "v")
            zrm.add(s[0] + "v")
        if s in ("nve", "lve"):
            mspy.add(s[0] + "t")

    jyutping: set[str] = set()
    if jp_dict_path is not None and jp_dict_path.is_file():
        for _, code, _ in _parse_rime_dict(jp_dict_path):
            for s in code.split():
                jyutping.add(s)
                if s.startswith("ng") and len(s) > 2 and s[2] in "aeiou":
                    jyutping.add(s[2:])
                if s.startswith("n") and len(s) > 1 and s[1] in "aeiou":
                    jyutping.add("l" + s[1:])
                if s.startswith("gwo") or s.startswith("kwo"):
                    jyutping.add(s[0] + s[2:])
                if s.startswith("jyu"):
                    jyutping.add("yu" + s[3:])
    return mandarin, sorted(jyutping), sorted(flypy), sorted(zrm), sorted(mspy)


def write_csw_lua_module(
    rows: list[tuple[str, str, int, bool]],
    out_path: Path,
    jp_dict_path: Path | None = DEFAULT_JP_DICT,
) -> None:
    mandarin_syls, jyutping_syls, flypy_codes, zrm_codes, mspy_codes = _collect_syllable_tables(jp_dict_path)
    word_lines = [
        f"{code}\t{display}\t{weight}\t{1 if is_prio else 0}"
        for display, code, weight, is_prio in rows
    ]
    # Folding multiplies collisions. Keep established terms and distinctive brand
    # spellings, and never split off two- or three-letter words on a compact pad.
    # Generate this list once so the first mixed query needn't scan every word.
    compact_words = [
        f"{display}:{weight}"
        for display, code, weight, is_prio in rows
        if len(code) >= 4 and code == display.lower() and (
            (is_prio and len(code) >= 5)
            or (weight >= 180 and not display.islower())
            or sum(ch.isupper() for ch in display) >= 2
        )
    ]
    exact2_lines = [
        f'  {code} = "{display}\\t{weight}\\t1",'
        for display, code, weight in TWO_LETTER_CSW_WORDS
    ]
    lua_src = "\n".join([
        "-- Songyan One-Breath CSW Vocabulary & Syllable Tables (Apache-2.0 / GPL-3.0-only).",
        "-- Auto-generated from dicts/songyan_en + dicts/songyan_en_hotwords + dicts/songyan_jyutping_chars.",
        "-- Regenerate via: python3 builder/build_csw_en_dict.py",
        "--",
        "-- Uses flat newline-delimited 3-char prefix buckets (zero inner Lua tables) to keep",
        "-- incremental Lua GC overhead negligible on every keystroke.",
        "",
        "local RAW_WORDS = [[",
        *word_lines,
        "]]",
        "local EXACT2 = {",
        *exact2_lines,
        "}",
        f'local RAW_MANDARIN = "{" ".join(mandarin_syls)}"',
        f'local RAW_JYUTPING = "{" ".join(jyutping_syls)}"',
        f'local RAW_FLYPY = "{" ".join(flypy_codes)}"',
        f'local RAW_ZRM = "{" ".join(zrm_codes)}"',
        f'local RAW_MSPY = "{" ".join(mspy_codes)}"',
        "",
        "local prefix3",
        "local function get_prefix3()",
        "  if prefix3 then return prefix3 end",
        "  local buckets = {}",
        "  for line in string.gmatch(RAW_WORDS, '[^\\n]+') do",
        "    local p3 = string.sub(line, 1, 3)",
        "    local list = buckets[p3]",
        "    if list then",
        "      list[#list + 1] = line",
        "    else",
        "      buckets[p3] = { line }",
        "    end",
        "  end",
        "  prefix3 = {}",
        "  for p3, list in pairs(buckets) do",
        "    prefix3[p3] = table.concat(list, '\\n')",
        "  end",
        "  return prefix3",
        "end",
        "",
        "local function parse_set(raw, pat)",
        "  local t = {}",
        "  for s in string.gmatch(raw, pat) do",
        "    t[s] = true",
        "  end",
        "  return t",
        "end",
        "",
        "return {",
        "  get_prefix3 = get_prefix3,",
        f'  compact_words = "{" ".join(compact_words)}",',
        "  exact2 = EXACT2,",
        "  mandarin_syls = parse_set(RAW_MANDARIN, '%a+'),",
        "  jyutping_syls = parse_set(RAW_JYUTPING, '%a+'),",
        "  flypy_codes = parse_set(RAW_FLYPY, '%a+'),",
        "  zrm_codes = parse_set(RAW_ZRM, '%a+'),",
        "  mspy_codes = parse_set(RAW_MSPY, '[%a;]+'),",
        "}",
        "",
    ])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(lua_src, encoding="utf-8")


def main() -> None:
    p = argparse.ArgumentParser(description="Build collision-filtered Lua one-breath CSW module.")
    p.add_argument("--en-dict", type=Path, default=DEFAULT_EN_DICT)
    p.add_argument("--en-hotwords", type=Path, default=DEFAULT_EN_HOTWORDS)
    p.add_argument("--jp-dict", type=Path, default=DEFAULT_JP_DICT)
    p.add_argument("--zh-lexicon", type=Path, default=DEFAULT_ZH_LEXICON)
    p.add_argument("--out", type=Path, default=DEFAULT_OUT)
    p.add_argument("--max-entries", type=int, default=DEFAULT_MAX_ENTRIES)
    p.add_argument("--min-en-weight", type=int, default=250)
    args = p.parse_args()

    zh_lex = args.zh_lexicon if args.zh_lexicon.is_file() else None
    jp_dict = args.jp_dict if args.jp_dict.is_file() else None
    rows, stats = build_csw_entries(
        en_dict_path=args.en_dict,
        en_hotwords_path=args.en_hotwords,
        jp_dict_path=jp_dict,
        zh_lexicon_path=zh_lex,
        max_entries=args.max_entries,
        min_en_weight=args.min_en_weight,
    )
    write_csw_lua_module(rows, args.out, jp_dict_path=jp_dict)
    print(
        f"[build_csw_en] Wrote {len(rows):,} entries -> {args.out} "
        f"({args.out.stat().st_size:,} bytes) | stats={json.dumps(stats)}"
    )


if __name__ == "__main__":
    main()
