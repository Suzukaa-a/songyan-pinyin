"""
Comprehensive Real-librime Test Suite for `songyan-pinyin` Schema Package (GPL-3.0-only).

Runs against REAL `librime` in completely isolated `.scratch/` workspaces (NEVER touches ~/Library/Rime!):
  - Verifies Lua triggers, OpenCC s2t/s2tw/s2hk/emoji, Pinyin, Double Pinyin and Jyutping,
    CompactSchemaAdapter preconditions, all 11 fuzzy pinyin pairs, punctuation & /fh symbols,
    English mixed input, app-settings vs user `.custom.yaml` coexistence, UserDictionary
    learning, and end-to-end release ZIP verification.

Usage:
  python3 tests/test_schema_librime.py --fast
  python3 tests/test_schema_librime.py --verify-zip dist/songyan-pinyin.zip
"""
from __future__ import annotations

import argparse
import ctypes as C
import ctypes.util
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_DIR = ROOT / "schema"
SCRATCH = ROOT / ".scratch"
INPUT_METHODS = ["songyan_pinyin", "songyan_flypy", "songyan_double_pinyin", "songyan_mspy", "songyan_jyutping"]
SQUIRREL_LIB = Path("/Library/Input Methods/Squirrel.app/Contents/Frameworks/librime.1.dylib")


def _find_librime() -> tuple[Path, list[Path]]:
    """Locate librime shared library and rime-plugins directory on macOS or Linux."""
    env_lib = os.environ.get("SONGYAN_LIBRIME_PATH")
    candidates: list[Path] = []
    if env_lib:
        candidates.append(Path(env_lib))
    candidates.extend([
        SQUIRREL_LIB,
        Path("/usr/lib/x86_64-linux-gnu/librime.so.1"),
        Path("/usr/lib/aarch64-linux-gnu/librime.so.1"),
        Path("/usr/lib/librime.so.1"),
    ])
    found = ctypes.util.find_library("rime")
    if found:
        candidates.append(Path(found))

    lib_path: Path | None = None
    for c in candidates:
        if c.is_file():
            lib_path = c
            break
    if lib_path is None and found:
        lib_path = Path(found)
    if lib_path is None:
        raise FileNotFoundError(
            "librime shared library not found (checked SONGYAN_LIBRIME_PATH, Squirrel.app, and system librime)"
        )

    plugin_dirs = [
        lib_path.parent / "rime-plugins",
        Path("/usr/lib/x86_64-linux-gnu/rime-plugins"),
        Path("/usr/lib/aarch64-linux-gnu/rime-plugins"),
        Path("/usr/lib/rime-plugins"),
    ]
    return lib_path, [d for d in plugin_dirs if d.is_dir()]


def _find_opencc_dir() -> Path:
    """Locate standard OpenCC s2t/s2tw/s2hk data directory on macOS or Linux."""
    candidates: list[Path] = []
    if os.environ.get("SONGYAN_OPENCC_DIR"):
        candidates.append(Path(os.environ["SONGYAN_OPENCC_DIR"]))
    android_repo = Path(os.environ.get("SONGYAN_ANDROID_DIR", str(ROOT.parent / "songyan-android")))
    candidates.extend([
        android_repo / "core/rime/src/main/assets/rime/opencc",
        Path("/usr/share/opencc"),
        Path("/opt/homebrew/share/opencc"),
        Path("/usr/local/share/opencc"),
    ])
    for d in candidates:
        if d.is_dir() and (d / "s2t.json").is_file():
            return d
    raise FileNotFoundError(
        "Bundled OpenCC dir (with s2t.json) not found; set SONGYAN_OPENCC_DIR or install opencc data"
    )

sys.path.insert(0, str(ROOT / "builder"))
import compile_rime_dict as compiler  # noqa: E402
import package_songyan_scheme as packager  # noqa: E402


# ------------------------------------------------------------------------------
# Minimal, self-contained ctypes wrapper around Squirrel librime.1.dylib
# (supports process_key, simulate_key_sequence, get_commit, set_option, get_option,
#  get_context, select_schema, deploy, and librime-lua plugin loading).
# ------------------------------------------------------------------------------
class RimeTraits(C.Structure):
    _fields_ = [
        ("data_size", C.c_int),
        ("shared_data_dir", C.c_char_p),
        ("user_data_dir", C.c_char_p),
        ("distribution_name", C.c_char_p),
        ("distribution_code_name", C.c_char_p),
        ("distribution_version", C.c_char_p),
        ("app_name", C.c_char_p),
        ("modules", C.POINTER(C.c_char_p)),
        ("min_log_level", C.c_int),
        ("log_dir", C.c_char_p),
        ("prebuilt_data_dir", C.c_char_p),
        ("staging_dir", C.c_char_p),
    ]


class RimeComposition(C.Structure):
    _fields_ = [
        ("length", C.c_int),
        ("cursor_pos", C.c_int),
        ("sel_start", C.c_int),
        ("sel_end", C.c_int),
        ("preedit", C.c_char_p),
    ]


class RimeCandidate(C.Structure):
    _fields_ = [("text", C.c_char_p), ("comment", C.c_char_p), ("reserved", C.c_void_p)]


class RimeMenu(C.Structure):
    _fields_ = [
        ("page_size", C.c_int),
        ("page_no", C.c_int),
        ("is_last_page", C.c_int),
        ("highlighted_candidate_index", C.c_int),
        ("num_candidates", C.c_int),
        ("candidates", C.POINTER(RimeCandidate)),
        ("select_keys", C.c_char_p),
    ]


class RimeContext(C.Structure):
    _fields_ = [
        ("data_size", C.c_int),
        ("composition", RimeComposition),
        ("menu", RimeMenu),
        ("commit_text_preview", C.c_char_p),
        ("select_labels", C.POINTER(C.c_char_p)),
    ]


class RimeCommit(C.Structure):
    _fields_ = [("data_size", C.c_int), ("text", C.c_char_p)]


def _rime_init_struct(obj):
    obj.data_size = C.sizeof(obj) - C.sizeof(C.c_int)
    return obj


# Resolve exact RimeApi function pointers by symbol name via dladdr so we never guess slot indices
class _DlInfo(C.Structure):
    _fields_ = [
        ("dli_fname", C.c_char_p),
        ("dli_fbase", C.c_void_p),
        ("dli_sname", C.c_char_p),
        ("dli_saddr", C.c_void_p),
    ]


class RealRime:
    """Isolated librime session helper (macOS Squirrel or Linux librime; loads core, dict, gears, lua)."""

    def __init__(self, shared: Path, user: Path, log_dir: Path, modules: list[str] | None = None):
        if modules is None:
            modules = ["core", "dict", "gears", "lua"]
        lib_path, plugin_dirs = _find_librime()
        self.lib = C.CDLL(str(lib_path), mode=C.RTLD_GLOBAL)
        self._plugins = []
        ext = ".dylib" if sys.platform == "darwin" else ".so"
        for mod in modules:
            for pdir in plugin_dirs:
                p = pdir / f"librime-{mod}{ext}"
                if p.is_file():
                    self._plugins.append(C.CDLL(str(p), mode=C.RTLD_GLOBAL))
                    break

        self.lib.rime_get_api.restype = C.c_void_p
        api_ptr = self.lib.rime_get_api()
        base = api_ptr + 8  # skip int data_size (+4B alignment padding)

        libc = C.CDLL(None)
        has_dladdr = hasattr(libc, "dladdr")
        slots: dict[str, int] = {}
        if has_dladdr:
            libc.dladdr.argtypes = [C.c_void_p, C.POINTER(_DlInfo)]
            libc.dladdr.restype = C.c_int
            for idx in range(110):
                fp = C.cast(base + 8 * idx, C.POINTER(C.c_void_p))[0]
                if not fp:
                    continue
                info = _DlInfo()
                if libc.dladdr(fp, C.byref(info)) and info.dli_sname:
                    raw = info.dli_sname.decode("utf-8", errors="ignore")
                    m = re.search(r"Rime[A-Z][A-Za-z0-9_]*", raw)
                    if m:
                        # Strip trailing Itanium ABI parameter type suffix after exact length-prefixed name
                        m2 = re.match(r"^_Z[L]?(\d+)([A-Za-z0-9_]+)", raw)
                        if m2:
                            nlen = int(m2.group(1))
                            slots[m2.group(2)[:nlen]] = fp
                        else:
                            slots[raw.lstrip("_")] = fp

        def bind(sym: str, res, *args):
            if sym in slots:
                return C.CFUNCTYPE(res, *args)(slots[sym])
            if hasattr(self.lib, sym):
                fn = getattr(self.lib, sym)
                fn.restype = res
                fn.argtypes = list(args)
                return fn
            raise RuntimeError(f"RimeApi symbol not found: {sym}")

        self._setup = bind("RimeSetup", None, C.POINTER(RimeTraits))
        self._initialize = bind("RimeInitialize", None, C.POINTER(RimeTraits))
        self._finalize = bind("RimeFinalize", None)
        self._start_maintenance = bind("RimeStartMaintenance", C.c_int, C.c_int)
        self._join_maintenance = bind("RimeJoinMaintenanceThread", None)
        self._create_session = bind("RimeCreateSession", C.c_size_t)
        self._destroy_session = bind("RimeDestroySession", C.c_int, C.c_size_t)
        self._process_key = bind("RimeProcessKey", C.c_int, C.c_size_t, C.c_int, C.c_int)
        self._simulate_keys = bind("RimeSimulateKeySequence", C.c_int, C.c_size_t, C.c_char_p)
        self._clear_composition = bind("RimeClearComposition", None, C.c_size_t)
        self._get_context = bind("RimeGetContext", C.c_int, C.c_size_t, C.POINTER(RimeContext))
        self._free_context = bind("RimeFreeContext", C.c_int, C.POINTER(RimeContext))
        self._get_commit = bind("RimeGetCommit", C.c_int, C.c_size_t, C.POINTER(RimeCommit))
        self._free_commit = bind("RimeFreeCommit", C.c_int, C.POINTER(RimeCommit))
        self._select_schema = bind("RimeSelectSchema", C.c_int, C.c_size_t, C.c_char_p)
        self._set_option = bind("RimeSetOption", None, C.c_size_t, C.c_char_p, C.c_int)
        self._set_property = bind("RimeSetProperty", None, C.c_size_t, C.c_char_p, C.c_char_p)
        self._get_option = bind("RimeGetOption", C.c_int, C.c_size_t, C.c_char_p)
        self._set_input = bind("RimeSetInput", C.c_int, C.c_size_t, C.c_char_p)

        self._mods = (C.c_char_p * (len(modules) + 1))(*[m.encode() for m in modules], None)
        t = _rime_init_struct(RimeTraits())
        t.shared_data_dir = str(shared).encode()
        t.user_data_dir = str(user).encode()
        t.distribution_name = b"SongyanSchemaTest"
        t.distribution_code_name = b"songyan_schema_test"
        t.distribution_version = b"1.0"
        t.app_name = b"rime.songyan_schema_test"
        t.modules = self._mods
        t.min_log_level = 2
        t.log_dir = str(log_dir).encode()
        t.staging_dir = str(user / "build").encode()
        self._traits = t
        self._setup(C.byref(t))
        self._initialize(C.byref(t))

    def deploy(self) -> None:
        self._start_maintenance(1)
        self._join_maintenance()

    def create_session(self, schema_id: str) -> int:
        sid = self._create_session()
        assert sid != 0, "RimeCreateSession returned 0"
        ok = self._select_schema(sid, schema_id.encode())
        assert ok, f"RimeSelectSchema({schema_id}) failed"
        return sid

    def destroy_session(self, sid: int) -> None:
        self._destroy_session(sid)

    def set_option(self, sid: int, name: str, value: bool) -> None:
        self._set_option(sid, name.encode(), 1 if value else 0)

    def set_property(self, sid: int, name: str, value: str) -> None:
        self._set_property(sid, name.encode(), value.encode())

    def get_option(self, sid: int, name: str) -> bool:
        return bool(self._get_option(sid, name.encode()))

    def candidates_for_keys(self, sid: int, keys: str, use_set_input: bool = False) -> tuple[list[str], int, str]:
        """Type keys and return (candidate_texts, page_size, preedit)."""
        self._clear_composition(sid)
        if use_set_input:
            self._set_input(sid, keys.encode())
        else:
            self._simulate_keys(sid, keys.encode())
        ctx = _rime_init_struct(RimeContext())
        cands: list[str] = []
        page_size = 0
        preedit = ""
        if self._get_context(sid, C.byref(ctx)):
            page_size = ctx.menu.page_size
            preedit = ctx.composition.preedit.decode("utf-8") if ctx.composition.preedit else ""
            for i in range(ctx.menu.num_candidates):
                txt = ctx.menu.candidates[i].text
                if txt:
                    cands.append(txt.decode("utf-8"))
            self._free_context(C.byref(ctx))
        return cands, page_size, preedit

    def commit_for_keys(self, sid: int, keys: str) -> str:
        """Type a key sequence and return committed text (if any)."""
        self._clear_composition(sid)
        self._simulate_keys(sid, keys.encode())
        commit = _rime_init_struct(RimeCommit())
        text = ""
        if self._get_commit(sid, C.byref(commit)):
            if commit.text:
                text = commit.text.decode("utf-8")
            self._free_commit(C.byref(commit))
        return text

    def process_key_commit(self, sid: int, keycode: int, mask: int = 0) -> tuple[bool, str]:
        """Send a single keycode via RimeProcessKey and return (handled, committed_text)."""
        handled = bool(self._process_key(sid, keycode, mask))
        commit = _rime_init_struct(RimeCommit())
        text = ""
        if self._get_commit(sid, C.byref(commit)):
            if commit.text:
                text = commit.text.decode("utf-8")
            self._free_commit(C.byref(commit))
        return handled, text

    def finalize(self) -> None:
        self._finalize()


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


def _install_bundled_opencc(shared_dir: Path) -> None:
    """Copy standard OpenCC s2t/s2tw/s2hk files into test shared dir."""
    opencc_dir = _find_opencc_dir()
    dst_dir = shared_dir / "opencc"
    dst_dir.mkdir(parents=True, exist_ok=True)
    for src in opencc_dir.iterdir():
        if src.is_file():
            dst = dst_dir / src.name
            if not dst.exists():
                shutil.copy2(src, dst)


def _build_fixture_lexicon() -> dict:
    """Compact synthetic lexicon for --fast mode (covers all test syllables & words)."""
    entries = [
        # Single chars
        ["中", "zhong", 50000, "char"], ["国", "guo", 45000, "char"], ["锅", "guo", 8000, "char"],
        ["你", "ni", 55000, "char"], ["好", "hao", 52000, "char"], ["松", "song", 12000, "char"],
        ["烟", "yan", 11000, "char"], ["粉", "fen", 15000, "char"], ["平", "ping", 22000, "char"],
        ["安", "an", 28000, "char"], ["儿", "er", 20000, "char"], ["绿", "lv", 18000, "char"],
        ["略", "lve", 12000, "char"], ["绝", "jue", 15000, "char"], ["水", "shui", 30000, "char"],
        ["知", "zhi", 35000, "char"], ["道", "dao", 35000, "char"], ["自", "zi", 32000, "char"],
        ["己", "ji", 32000, "char"], ["南", "nan", 25000, "char"], ["蓝", "lan", 20000, "char"],
        ["人", "ren", 60000, "char"], ["来", "lai", 45000, "char"], ["发", "fa", 30000, "char"],
        ["花", "hua", 25000, "char"], ["陈", "chen", 18000, "char"], ["成", "cheng", 30000, "char"],
        ["心", "xin", 35000, "char"], ["星", "xing", 22000, "char"], ["反", "fan", 20000, "char"],
        ["房", "fang", 22000, "char"], ["见", "jian", 28000, "char"], ["江", "jiang", 20000, "char"],
        ["关", "guan", 26000, "char"], ["光", "guang", 24000, "char"], ["是", "shi", 80000, "char"],
        ["四", "si", 30000, "char"], ["吃", "chi", 26000, "char"], ["次", "ci", 25000, "char"],
        ["开", "kai", 36000, "char"], ["公", "gong", 30000, "char"], ["司", "si", 25000, "char"],
        ["式", "shi", 18000, "char"], ["示", "shi", 14000, "char"], ["爱", "ai", 40000, "char"],
        ["台", "tai", 25000, "char"], ["湾", "wan", 20000, "char"], ["里", "li", 40000, "char"],
        ["面", "mian", 30000, "char"], ["体", "ti", 32000, "char"], ["繁", "fan", 14000, "char"],
        ["时", "shi", 45000, "char"], ["间", "jian", 38000, "char"], ["笔", "bi", 18000, "char"],
        ["日", "ri", 30000, "char"], ["期", "qi", 25000, "char"],
        ["钱", "qian", 32000, "char"], ["前", "qian", 38000, "char"], ["小", "xiao", 45000, "char"],
        # Words
        ["前面", "qian mian", 60000, "word"],
        ["你好", "ni hao", 90000, "word"],
        ["中国", "zhong guo", 95000, "word"],
        ["松烟", "song yan", 60000, "word"],
        ["平安", "ping an", 55000, "word"],
        ["开心", "kai xin", 70000, "word"],
        ["知道", "zhi dao", 85000, "word"],
        ["自己", "zi ji", 80000, "word"],
        ["公司", "gong si", 75000, "word"],
        ["公式", "gong shi", 50000, "word"],
        ["攻势", "gong shi", 30000, "word"],
        ["公示", "gong shi", 20000, "word"],
        ["繁体", "fan ti", 40000, "word"],
        ["台湾", "tai wan", 60000, "word"],
        ["里面", "li mian", 65000, "word"],
        ["软件", "ruan jian", 55000, "word"],
        ["时间", "shi jian", 75000, "word"],
        ["日期", "ri qi", 50000, "word"],
        ["星期", "xing qi", 50000, "word"],
        ["纳米", "na mi", 20000, "word"],
        ["拉面", "la mian", 35000, "word"],
        ["绿色", "lv se", 40000, "word"],
        ["省略", "sheng lve", 30000, "word"],
        ["绝对", "jue dui", 45000, "word"],
        ["而且", "er qie", 65000, "word"],
        ["水果", "shui guo", 55000, "word"],
        ["发现", "fa xian", 65000, "word"],
        ["花生", "hua sheng", 40000, "word"],
        ["人民", "ren min", 65000, "word"],
        ["关心", "guan xin", 50000, "word"],
        ["光明", "guang ming", 45000, "word"],
        ["见面", "jian mian", 55000, "word"],
        ["江湖", "jiang hu", 40000, "word"],
        ["城市", "cheng shi", 60000, "word"],
        ["成功", "cheng gong", 60000, "word"],
        ["吃亏", "chi kui", 30000, "word"],
        ["次数", "ci shu", 35000, "word"],
        ["事实", "shi shi", 50000, "word"],
        ["四十", "si shi", 40000, "word"],
        ["送盐分", "song yan fen", 15000, "word"],
        # Phrases (5+ chars)
        ["中华人民共和国", "zhong hua ren min gong he guo", 40000, "phrase"],
    ]
    # Add missing single chars referenced in words
    present = {e[0] for e in entries if len(e[0]) == 1}
    extra_chars = [
        ("米", "mi"), ("拉", "la"), ("色", "se"), ("省", "sheng"), ("对", "dui"),
        ("且", "qie"), ("果", "guo"), ("现", "xian"), ("生", "sheng"), ("民", "min"),
        ("明", "ming"), ("湖", "hu"), ("城", "cheng"), ("市", "shi"), ("功", "gong"),
        ("亏", "kui"), ("数", "shu"), ("事", "shi"), ("实", "shi"), ("十", "shi"),
        ("送", "song"), ("盐", "yan"), ("分", "fen"), ("华", "hua"), ("共", "gong"),
        ("和", "he"), ("软", "ruan"), ("件", "jian"), ("攻", "gong"), ("势", "shi"),
    ]
    for ch, py in extra_chars:
        if ch not in present:
            entries.append([ch, py, 10000, "char"])
            present.add(ch)
    return {"entries": entries}


# ------------------------------------------------------------------------------
# Subprocess runner helper: Squirrel librime has process-global singletons so
# distinct configurations (e.g. fuzzy ON vs OFF, custom.yaml coexistence, etc.)
# run cleanly inside isolated child processes with zero cross-test pollution!
# ------------------------------------------------------------------------------
def _run_case_in_subproc(case_name: str, payload: dict) -> dict:
    proc = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--_worker", case_name],
        input=json.dumps(payload, ensure_ascii=False),
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"Worker `{case_name}` failed (rc={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith("__RESULT__"):
            return json.loads(line[len("__RESULT__"):])
    raise AssertionError(f"Worker `{case_name}` produced no __RESULT__ line:\n{proc.stdout}\n{proc.stderr}")


def _prep_dirs(base: Path, pkg_dir: Path, name: str, app_settings: str | None = None, custom_files: dict[str, str] | None = None) -> tuple[Path, Path, Path]:
    case_dir = base / name
    shared = case_dir / "shared"
    user = case_dir / "user"
    log = case_dir / "log"
    shutil.copytree(pkg_dir, shared)
    _install_bundled_opencc(shared)
    user.mkdir(parents=True, exist_ok=True)
    log.mkdir(parents=True, exist_ok=True)
    if app_settings is not None:
        (user / "songyan_app_settings.yaml").write_text(app_settings, encoding="utf-8")
    if custom_files:
        for fn, body in custom_files.items():
            (user / fn).write_text(body, encoding="utf-8")
    return shared, user, log


# ------------------------------------------------------------------------------
# Individual Real-librime Worker Tests
# ------------------------------------------------------------------------------
def worker_default_input_methods(payload: dict) -> dict:
    """Deploy the same input methods a fresh install discovers."""
    base = Path(payload["work_dir"])
    pkg = Path(payload["pkg_dir"])
    s0, u0, l0 = _prep_dirs(base, pkg, "default_methods")
    r0 = RealRime(s0, u0, l0)
    r0.deploy()
    r0.finalize()
    build0 = u0 / "build"
    for sid in INPUT_METHODS:
        assert (build0 / f"{sid}.prism.bin").is_file(), f"Default deploy missing {sid}.prism.bin"
    return {"default_schemas": len(INPUT_METHODS)}


def worker_all_4_input_methods(payload: dict) -> dict:
    base = Path(payload["work_dir"])
    pkg = Path(payload["pkg_dir"])
    all4_custom = (
        "patch:\n"
        "  schema_list:\n"
        "    - schema: songyan_pinyin\n"
        "    - schema: songyan_flypy\n"
        "    - schema: songyan_double_pinyin\n"
        "    - schema: songyan_mspy\n"
    )
    shared, user, log = _prep_dirs(base, pkg, "all4", custom_files={"default.custom.yaml": all4_custom})
    r = RealRime(shared, user, log)
    r.deploy()

    checks = [
        # (schema_id, key_seq, expected_top_or_in_top5, must_be_top1)
        ("songyan_pinyin", "nihao", "你好", True),
        ("songyan_pinyin", "zhongguo", "中国", True),
        ("songyan_pinyin", "songyan", "松烟", True),
        ("songyan_pinyin", "zhonghuarenmingongheguo", "中华人民共和国", True),
        # Xiaohe (小鹤): ni hao -> nihc, zhong guo -> vsgo, song yan -> ssyj, ping an -> pkan,
        # qian -> qm, xiao -> xn, jian mian -> jmmm
        ("songyan_flypy", "nihc", "你好", True),
        ("songyan_flypy", "vsgo", "中国", True),
        ("songyan_flypy", "ssyj", "松烟", True),
        ("songyan_flypy", "pkan", "平安", True),
        ("songyan_flypy", "qm", "前", False),
        ("songyan_flypy", "xn", "小", True),
        ("songyan_flypy", "qmmm", "前面", True),
        # Ziranma (自然码): ni hao -> nihk, zhong guo -> vsgo, song yan -> ssyj, ping an -> pyan,
        # qian -> qm (-ian before -an), xiao -> xc (-iao before -ao), jian mian -> jmmm
        ("songyan_double_pinyin", "nihk", "你好", True),
        ("songyan_double_pinyin", "vsgo", "中国", True),
        ("songyan_double_pinyin", "ssyj", "松烟", True),
        ("songyan_double_pinyin", "pyan", "平安", True),
        ("songyan_double_pinyin", "qm", "前", False),
        ("songyan_double_pinyin", "xc", "小", True),
        ("songyan_double_pinyin", "qmmm", "前面", True),
        ("songyan_double_pinyin", "jmmm", "见面", True),
        # Microsoft (微软): ni hao -> nihk, zhong guo -> vsgo, ping an -> p;oj, lv -> ly,
        # qian -> qm (-ian before -an), xiao -> xc (-iao before -ao)
        ("songyan_mspy", "nihk", "你好", True),
        ("songyan_mspy", "vsgo", "中国", True),
        ("songyan_mspy", "p;oj", "平安", True),
        ("songyan_mspy", "ly", "绿", False),
        ("songyan_mspy", "qm", "前", False),
        ("songyan_mspy", "xc", "小", True),
        ("songyan_mspy", "qmmm", "前面", True),
        ("songyan_mspy", "jmmm", "见面", True),
    ]

    details = []
    for schema_id, seq, expected, must_top1 in checks:
        sid = r.create_session(schema_id)
        use_set = ";" in seq
        cands, _, _ = r.candidates_for_keys(sid, seq, use_set_input=use_set)
        r.destroy_session(sid)
        if must_top1:
            assert cands and cands[0] == expected, (
                f"{schema_id}('{seq}'): expected top1={expected}, got {cands[:6]}"
            )
        else:
            assert expected in cands[:9], (
                f"{schema_id}('{seq}'): expected {expected} in top9, got {cands[:9]}"
            )
        details.append({"schema": schema_id, "seq": seq, "expected": expected, "top3": cands[:3]})

    # Verify CompactSchemaAdapter preconditions on the COMPILED schemas in user/build/:
    # - Exactly one default-namespace producer: `script_translator` (`table_translator@songyan_en` is auxiliary)
    # - `keyboard_adapter_source: canonical_pinyin` present
    # - `translator/dictionary: songyan_pinyin` present
    for sid in ("songyan_pinyin", "songyan_flypy", "songyan_double_pinyin", "songyan_mspy"):
        compiled_txt = (user / "build" / f"{sid}.schema.yaml").read_text(encoding="utf-8")
        assert "keyboard_adapter_source: canonical_pinyin" in compiled_txt, (
            f"Compiled {sid} missing keyboard_adapter_source: canonical_pinyin"
        )
        m_tr = re.search(r"(?m)^  translators:\n((?:    - .+\n)+)", compiled_txt)
        assert m_tr, f"Compiled {sid} missing engine/translators"
        translators = [ln.strip().lstrip("- ").strip('"') for ln in m_tr.group(1).splitlines() if ln.strip()]
        default_producers = [
            t for t in translators
            if t in ("script_translator", "table_translator")
        ]
        assert default_producers == ["script_translator"], (
            f"CompactSchemaAdapter primaryProducer check failed on {sid}: translators={translators}"
        )

    r.finalize()
    return {"passed": len(details), "compact_adapter_verified": 4, "details": details}


def worker_fuzzy_pinyin(payload: dict) -> dict:
    base = Path(payload["work_dir"])
    pkg = Path(payload["pkg_dir"])
    default_settings = (pkg / "songyan_app_settings.yaml").read_text(encoding="utf-8")

    # 1. Default OFF: typing `zidao` must NOT produce `知道`; `lamian` must NOT produce `纳米`; `kaixing` must NOT produce `开心`
    s1, u1, l1 = _prep_dirs(base, pkg, "fuzzy_off")
    r1 = RealRime(s1, u1, l1)
    r1.deploy()
    sid1 = r1.create_session("songyan_pinyin")
    c_off_zh, _, _ = r1.candidates_for_keys(sid1, "zidao")
    c_off_nl, _, _ = r1.candidates_for_keys(sid1, "lami")
    c_off_in, _, _ = r1.candidates_for_keys(sid1, "kaixing")
    assert "知道" not in c_off_zh[:9], f"Fuzzy OFF unexpectedly matched 知道 for zidao: {c_off_zh[:9]}"
    assert "纳米" not in c_off_nl[:9], f"Fuzzy OFF unexpectedly matched 纳米 for lami: {c_off_nl[:9]}"
    assert "开心" not in c_off_in[:9], f"Fuzzy OFF unexpectedly matched 开心 for kaixing: {c_off_in[:9]}"
    r1.destroy_session(sid1)
    r1.finalize()

    return {"off_verified": True}


def worker_fuzzy_pinyin_on(payload: dict) -> dict:
    base = Path(payload["work_dir"])
    pkg = Path(payload["pkg_dir"])
    default_settings = (pkg / "songyan_app_settings.yaml").read_text(encoding="utf-8")

    # Enable 10 fuzzy pairs (intentionally leaving `ian/iang` OFF to verify `an/ang` doesn't leak into `ian/iang`!)
    fuzzy_block = """fuzzy_algebra:
  __include: songyan_algebra:/fuzzy_empty
  __patch:
    - songyan_algebra:/patch_fuzzy_zh_z
    - songyan_algebra:/patch_fuzzy_ch_c
    - songyan_algebra:/patch_fuzzy_sh_s
    - songyan_algebra:/patch_fuzzy_n_l
    - songyan_algebra:/patch_fuzzy_r_l
    - songyan_algebra:/patch_fuzzy_f_h
    - songyan_algebra:/patch_fuzzy_an_ang
    - songyan_algebra:/patch_fuzzy_en_eng
    - songyan_algebra:/patch_fuzzy_in_ing
    - songyan_algebra:/patch_fuzzy_uan_uang"""
    custom_settings = default_settings.replace(
        "fuzzy_algebra:\n  __include: songyan_algebra:/fuzzy_empty\n  __patch: []",
        fuzzy_block,
    )
    assert "patch_fuzzy_zh_z" in custom_settings

    s2, u2, l2 = _prep_dirs(
        base,
        pkg,
        "fuzzy_on",
        app_settings=custom_settings,
        custom_files={
            "default.custom.yaml": (
                "patch:\n"
                "  schema_list:\n"
                "    - schema: songyan_pinyin\n"
                "    - schema: songyan_flypy\n"
            )
        },
    )
    r2 = RealRime(s2, u2, l2)
    r2.deploy()

    sid = r2.create_session("songyan_pinyin")
    # Check each enabled pair works
    fuzzy_cases = [
        ("zh/z", "zidao", "知道"),
        ("ch/c", "cishu", "次数"),
        ("ch/c_rev", "chikui", "吃亏"),
        ("ch/c_fuzzy", "cikui", "吃亏"),
        ("sh/s", "sishi", "事实"),
        ("n/l", "lami", "纳米"),
        ("r/l", "lenmin", "人民"),
        ("f/h", "haxian", "发现"),
        ("an/ang", "fangti", "繁体"),
        ("en/eng", "chenshi", "城市"),
        ("in/ing", "kaixing", "开心"),
        ("uan/uang", "guangxin", "关心"),
    ]
    for label, seq, expected in fuzzy_cases:
        cands, _, _ = r2.candidates_for_keys(sid, seq)
        assert expected in cands[:9], f"Fuzzy {label} ('{seq}') missing {expected}: {cands[:9]}"

    # Verify `an/ang` did NOT leak into `ian/iang` (since `ian/iang` is OFF):
    c_no_leak, _, _ = r2.candidates_for_keys(sid, "jiangmian")
    assert "见面" not in c_no_leak[:9], f"an/ang leaked into ian/iang! jiangmian -> {c_no_leak[:9]}"
    r2.destroy_session(sid)

    # Also verify fuzzy works BEFORE double-pinyin rules (Flypy: zhong guo normally `vsgo`, fuzzy `zsgo`!)
    sid_fly = r2.create_session("songyan_flypy")
    c_fly_fuzzy, _, _ = r2.candidates_for_keys(sid_fly, "zsgo")
    assert "中国" in c_fly_fuzzy[:9], f"Flypy + zh/z fuzzy ('zsgo') missing 中国: {c_fly_fuzzy[:9]}"
    r2.destroy_session(sid_fly)

    r2.finalize()
    return {"on_pairs_verified": len(fuzzy_cases), "no_ian_leak": True, "flypy_fuzzy_ok": True}


def worker_fuzzy_ian_iang(payload: dict) -> dict:
    """Explicitly test the 11th fuzzy pair (ian/iang) ON so all 11 pairs are real-librime verified."""
    base = Path(payload["work_dir"])
    pkg = Path(payload["pkg_dir"])
    default_settings = (pkg / "songyan_app_settings.yaml").read_text(encoding="utf-8")
    custom_settings = default_settings.replace(
        "fuzzy_algebra:\n  __include: songyan_algebra:/fuzzy_empty\n  __patch: []",
        "fuzzy_algebra:\n  __include: songyan_algebra:/fuzzy_empty\n  __patch:\n    - songyan_algebra:/patch_fuzzy_ian_iang",
    )
    s, u, l = _prep_dirs(base, pkg, "fuzzy_ian", app_settings=custom_settings)
    r = RealRime(s, u, l)
    r.deploy()
    sid = r.create_session("songyan_pinyin")
    c1, _, _ = r.candidates_for_keys(sid, "jiangmian")
    c2, _, _ = r.candidates_for_keys(sid, "jianhu")
    assert "见面" in c1[:9], f"Fuzzy ian/iang ('jiangmian') missing 见面: {c1[:9]}"
    assert "江湖" in c2[:9], f"Fuzzy ian/iang ('jianhu') missing 江湖: {c2[:9]}"
    r.destroy_session(sid)
    r.finalize()
    return {"ian_iang_verified": True}


def worker_opencc_and_emoji(payload: dict) -> dict:
    base = Path(payload["work_dir"])
    pkg = Path(payload["pkg_dir"])
    s, u, l = _prep_dirs(base, pkg, "opencc_emoji")
    r = RealRime(s, u, l)
    r.deploy()

    sid = r.create_session("songyan_pinyin")
    # Default: simplified, emoji OFF
    c_simp, _, _ = r.candidates_for_keys(sid, "fanti")
    assert c_simp and c_simp[0] == "繁体", f"Expected 繁体, got {c_simp[:5]}"
    c_emo_off, _, _ = r.candidates_for_keys(sid, "kaixin")
    assert c_emo_off and c_emo_off[0] == "开心" and "😄" not in c_emo_off[:6], (
        f"Emoji OFF should not show 😄: {c_emo_off[:6]}"
    )

    # Enable zht (s2t.json): 繁体 -> 繁體
    r.set_option(sid, "simplification", False)
    r.set_option(sid, "zht", True)
    c_zht, _, _ = r.candidates_for_keys(sid, "fanti")
    assert c_zht and c_zht[0] == "繁體", f"zht(s2t) expected 繁體, got {c_zht[:5]}"

    # Enable zh_tw (s2tw.json): 台湾 -> 臺灣, 里面 -> 裡面
    r.set_option(sid, "zht", False)
    r.set_option(sid, "zh_tw", True)
    c_tw1, _, _ = r.candidates_for_keys(sid, "taiwan")
    c_tw2, _, _ = r.candidates_for_keys(sid, "limian")
    assert c_tw1 and c_tw1[0] == "臺灣", f"zh_tw(s2tw) expected 臺灣, got {c_tw1[:5]}"
    assert c_tw2 and c_tw2[0] == "裡面", f"zh_tw(s2tw) expected 裡面, got {c_tw2[:5]}"

    # Enable zh_hk (s2hk.json): 里面 -> 裡面, 台湾 -> 台灣
    r.set_option(sid, "zh_tw", False)
    r.set_option(sid, "zh_hk", True)
    c_hk, _, _ = r.candidates_for_keys(sid, "taiwan")
    assert c_hk and c_hk[0] == "台灣", f"zh_hk(s2hk) expected 台灣, got {c_hk[:5]}"

    # Back to simplified + turn Emoji ON
    r.set_option(sid, "zh_hk", False)
    r.set_option(sid, "simplification", True)
    r.set_option(sid, "emoji", True)
    c_emo_on, _, _ = r.candidates_for_keys(sid, "kaixin")
    assert c_emo_on and c_emo_on[0] == "开心", f"Emoji ON should keep Chinese #1: {c_emo_on[:6]}"
    assert "😄" in c_emo_on[:6], f"Emoji ON missing 😄 for kaixin: {c_emo_on[:6]}"

    r.destroy_session(sid)
    r.finalize()
    return {
        "s2t": c_zht[0],
        "s2tw": [c_tw1[0], c_tw2[0]],
        "s2hk": c_hk[0],
        "emoji_on": c_emo_on[:4],
    }


def worker_punct_symbols_en_lua(payload: dict) -> dict:
    base = Path(payload["work_dir"])
    pkg = Path(payload["pkg_dir"])
    s, u, l = _prep_dirs(base, pkg, "punct_en_lua")
    r = RealRime(s, u, l)
    r.deploy()

    sid = r.create_session("songyan_pinyin")

    # 1. Chinese punctuation & paired quotes
    h_c, comma = r.process_key_commit(sid, ord(","))
    h_p, period = r.process_key_commit(sid, ord("."))
    h_q1, q1 = r.process_key_commit(sid, ord('"'))
    h_q2, q2 = r.process_key_commit(sid, ord('"'))
    assert h_c and comma == "，", f"Expected handled=True, ， got {(h_c, comma)!r}"
    assert h_p and period == "。", f"Expected handled=True, 。 got {(h_p, period)!r}"
    assert h_q1 and h_q2 and q1 == "“" and q2 == "”", f"Expected paired quotes “”, got {(q1, q2)!r}"

    # 2. ASCII punctuation mode: librime passes ASCII punctuation straight through (handled=False)
    r.set_option(sid, "ascii_punct", True)
    h_en, en_comma = r.process_key_commit(sid, ord(","))
    assert (not h_en) and en_comma == "", f"ascii_punct expected pass-through (False, ''), got {(h_en, en_comma)!r}"
    r.set_option(sid, "ascii_punct", False)

    # 3. Quick symbols /fh, /jt, /bq
    c_fh, _, _ = r.candidates_for_keys(sid, "/fh")
    c_jt, _, _ = r.candidates_for_keys(sid, "/jt")
    c_bq, _, _ = r.candidates_for_keys(sid, "/bq")
    assert "！" in c_fh and "？" in c_fh, f"/fh missing expected symbols: {c_fh[:9]}"
    assert "→" in c_jt and "←" in c_jt, f"/jt missing arrows: {c_jt[:9]}"
    assert any("ω" in x or "▽" in x for x in c_bq), f"/bq missing kaomoji: {c_bq[:9]}"

    # 4. English mixed input (top-1 for pure English, NEVER beats Chinese on Chinese collisions)
    en_pure_cases = [
        ("hello", "hello"),
        ("python", "Python"),
        ("android", "Android"),
        ("google", "Google"),
        ("iphone", "iPhone"),
        ("github", "GitHub"),
        ("wifi", "WiFi"),
        ("json", "JSON"),
        ("macos", "macOS"),
        ("chatgpt", "ChatGPT"),
        ("icloud", "iCloud"),
        ("imessage", "iMessage"),
        ("watchos", "watchOS"),
        ("ipados", "iPadOS"),
        ("airtag", "AirTag"),
        ("download", "download"),
        ("settings", "settings"),
        ("keyboard", "keyboard"),
    ]
    for seq, expected in en_pure_cases:
        cands, _, _ = r.candidates_for_keys(sid, seq)
        assert cands and cands[0] == expected, f"English '{seq}': expected {expected} #1, got {cands[:5]}"

    # Chinese collision safety: exact Chinese pinyin syllables present in the dict MUST stay #1!
    for seq in ("ai", "an", "he", "nihao", "zhongguo"):
        c_zh, _, _ = r.candidates_for_keys(sid, seq)
        assert c_zh and not c_zh[0].isascii(), (
            f"Chinese collision safety failed on '{seq}': English hijacked #1 -> {c_zh[:5]}"
        )
    c_ai, _, _ = r.candidates_for_keys(sid, "ai")
    assert c_ai and c_ai[0] == "爱", f"Chinese collision safety failed on 'ai': {c_ai[:5]}"
    assert "AI" in c_ai[:9], f"Expected AI in candidates for 'ai': {c_ai[:9]}"

    # 4b. Standalone ABC English mode (`songyan_en` schema with lua_filter@*songyan_en_rank)
    sid_en = r.create_session("songyan_en")
    abc_cases = [
        ("th", ["the", "this", "that"]),
        ("andr", ["Android"]),
        ("iph", ["iPhone"]),
        ("git", ["Git", "GitHub"]),
        ("wor", ["work"]),
        ("sys", ["system"]),
        ("dont", ["don't"]),
        ("cant", ["can't"]),
        ("tomor", ["tomorrow"]),
        ("becau", ["because"]),
    ]
    for seq, expected_items in abc_cases:
        c_abc, _, _ = r.candidates_for_keys(sid_en, seq)
        for item in expected_items:
            assert item in c_abc[:5], f"ABC English '{seq}' missing {item!r} in top-5: {c_abc[:5]}"
    r.destroy_session(sid_en)

    # 5. Lua quick triggers: rq / date, sj / time, xq / week, ts / timestamp, rmb1234.56
    today_iso = datetime.date.today().strftime("%Y-%m-%d")
    c_rq, _, _ = r.candidates_for_keys(sid, "rq")
    c_date, _, _ = r.candidates_for_keys(sid, "date")
    c_sj, _, _ = r.candidates_for_keys(sid, "sj")
    c_xq, _, _ = r.candidates_for_keys(sid, "xq")
    c_ts, _, _ = r.candidates_for_keys(sid, "timestamp")
    c_rmb, _, _ = r.candidates_for_keys(sid, "rmb1234.56", use_set_input=True)

    assert today_iso in c_rq[:9], f"rq missing {today_iso}: {c_rq[:9]}"
    assert today_iso in c_date[:9], f"date missing {today_iso}: {c_date[:9]}"
    assert any(re.match(r"^\d{2}:\d{2}$", x) for x in c_sj[:9]), f"sj missing HH:MM: {c_sj[:9]}"
    assert any(x.startswith("星期") for x in c_xq[:9]), f"xq missing 星期X: {c_xq[:9]}"
    assert any(re.match(r"^\d{10}$", x) for x in c_ts[:9]), f"timestamp missing 10-digit epoch: {c_ts[:9]}"
    assert c_rmb and c_rmb[0] == "壹仟贰佰叁拾肆元伍角陆分", f"rmb1234.56 failed: {c_rmb[:5]}"
    for raw, upper in (
        ("rmb10001", "壹万零壹元整"),
        ("rmb100010001.05", "壹亿零壹万零壹元零伍分"),
        ("rmb100000001", "壹亿零壹元整"),
    ):
        choices, _, _ = r.candidates_for_keys(sid, raw, use_set_input=True)
        assert choices and choices[0] == upper, f"{raw}: {choices[:5]}"
    choices, _, _ = r.candidates_for_keys(sid, "rmb1.234", use_set_input=True)
    assert "壹元贰角叁分" not in choices, f"Truncated fractional amount: {choices[:5]}"

    r.destroy_session(sid)
    r.finalize()
    return {
        "punct_ok": True,
        "symbols_fh_count": len(c_fh),
        "en_verified": len(en_pure_cases),
        "lua_date": today_iso,
        "lua_rmb": c_rmb[0],
    }


def worker_coexistence_and_toggles(payload: dict) -> dict:
    """Verify non-destructive coexistence of songyan_app_settings.yaml + user songyan_pinyin.custom.yaml."""
    base = Path(payload["work_dir"])
    pkg = Path(payload["pkg_dir"])
    default_settings = (pkg / "songyan_app_settings.yaml").read_text(encoding="utf-8")

    # App UI writes songyan_app_settings.yaml:
    # - emoji_reset: 1 (ON)
    # - en_tag: songyan_en_disabled (OFF)
    # - date_enabled: false (OFF)
    # - punct_half_shape: corner brackets 「」
    # - fuzzy zh/z ON
    app_yaml = (
        default_settings
        .replace("emoji_reset: 0", "emoji_reset: 1")
        .replace("en_tag: abc", "en_tag: songyan_en_disabled")
        .replace("date_enabled: true", "date_enabled: false")
        .replace("songyan_symbols:/half_shape_paired", "songyan_symbols:/half_shape_corner")
        .replace(
            "fuzzy_algebra:\n  __include: songyan_algebra:/fuzzy_empty\n  __patch: []",
            "fuzzy_algebra:\n  __include: songyan_algebra:/fuzzy_empty\n  __patch:\n    - songyan_algebra:/patch_fuzzy_zh_z",
        )
    )

    # Power user hand-wrote songyan_pinyin.custom.yaml:
    # - custom menu/page_size: 5 (independent key)
    # - overrides `songyan_date/enabled: true` (colliding key: user's .custom.yaml MUST win over app settings!)
    user_custom_yaml = (
        "patch:\n"
        "  menu/page_size: 5\n"
        "  songyan_date/enabled: true\n"
        "  songyan_grammar/edge_penalty: -3.5\n"
    )
    s, u, l = _prep_dirs(
        base,
        pkg,
        "coexist",
        app_settings=app_yaml,
        custom_files={
            "default.custom.yaml": (
                "patch:\n"
                "  schema_list:\n"
                "    - schema: songyan_pinyin\n"
                "    - schema: songyan_flypy\n"
            ),
            "songyan_pinyin.custom.yaml": user_custom_yaml,
        },
    )
    r = RealRime(s, u, l)
    r.deploy()

    sid = r.create_session("songyan_pinyin")
    # 1. App settings took effect: emoji ON, fuzzy zh/z ON, English OFF, corner quotes 「」
    c_emo, page_size, _ = r.candidates_for_keys(sid, "kaixin")
    assert "😄" in c_emo[:5], f"App setting emoji_reset=1 did not apply: {c_emo[:5]}"
    assert page_size == 5, f"User custom menu/page_size=5 was lost! got {page_size}"

    c_fz, _, _ = r.candidates_for_keys(sid, "zidao")
    assert "知道" in c_fz[:5], f"App setting fuzzy zh/z did not apply: {c_fz[:5]}"

    c_en_off, _, _ = r.candidates_for_keys(sid, "python")
    assert "Python" not in c_en_off[:5], f"App setting en_tag=songyan_en_disabled failed: {c_en_off[:5]}"

    r._clear_composition(sid)
    _, cq1 = r.process_key_commit(sid, ord('"'))
    _, cq2 = r.process_key_commit(sid, ord('"'))
    assert cq1 == "「" and cq2 == "」", f"App setting corner quotes failed: {cq1!r}, {cq2!r}"

    # 2. User .custom.yaml beat app_settings on colliding key `songyan_date/enabled: true`!
    today_iso = datetime.date.today().strftime("%Y-%m-%d")
    c_rq, _, _ = r.candidates_for_keys(sid, "rq")
    assert today_iso in c_rq[:5], f"User custom songyan_date/enabled=true did not override app_settings: {c_rq[:5]}"

    # 3. Verify compiled schema recorded user's edge_penalty: -3.5 while songyan_pinyin.custom.yaml stayed untouched
    compiled_schema = (u / "build" / "songyan_pinyin.schema.yaml").read_text(encoding="utf-8")
    assert re.search(r'edge_penalty:\s*"?-3\.5"?', compiled_schema), (
        "User custom edge_penalty: -3.5 missing in compiled schema"
    )
    assert (u / "songyan_pinyin.custom.yaml").read_text(encoding="utf-8") == user_custom_yaml

    # 4. On another schema WITHOUT .custom.yaml (songyan_flypy), app_settings date_enabled=false STILL applies!
    sid_fly = r.create_session("songyan_flypy")
    c_fly_date, _, _ = r.candidates_for_keys(sid_fly, "date")
    assert today_iso not in c_fly_date[:5], f"App setting date_enabled=false failed on songyan_flypy: {c_fly_date[:5]}"
    r.destroy_session(sid_fly)

    r.destroy_session(sid)
    r.finalize()
    return {
        "app_settings_active": True,
        "user_custom_precedence_verified": True,
        "user_custom_untouched": True,
    }


def worker_userdict_learning(payload: dict) -> dict:
    """Verify existing word promotion, OOV new-word learning, and cross-schema user_dict sharing."""
    base = Path(payload["work_dir"])
    pkg = Path(payload["pkg_dir"])
    s, u, l = _prep_dirs(
        base,
        pkg,
        "userdict",
        custom_files={
            "default.custom.yaml": (
                "patch:\n"
                "  schema_list:\n"
                "    - schema: songyan_pinyin\n"
                "    - schema: songyan_flypy\n"
            )
        },
    )
    r = RealRime(s, u, l)
    r.deploy()

    sid = r.create_session("songyan_pinyin")
    # 1. Existing word promotion: pick candidate #3 of `gongshi` and commit 3 times
    before, _, _ = r.candidates_for_keys(sid, "gongshi")
    assert len(before) >= 3, f"Expected >=3 candidates for gongshi, got {before}"
    target = before[2]
    for _ in range(3):
        cur, _, _ = r.candidates_for_keys(sid, "gongshi")
        idx = cur.index(target)
        r.commit_for_keys(sid, f"gongshi{idx + 1}")
    after, _, _ = r.candidates_for_keys(sid, "gongshi")
    assert after and after[0] == target, f"Existing word '{target}' failed to promote to #1: {after[:5]}"

    # 2. OOV new-word learning: `zhongguo` -> compose `中` + `锅` = `中锅`
    c_zg, _, _ = r.candidates_for_keys(sid, "zhongguo")
    assert c_zg and c_zg[0] == "中国", f"Expected 中国 #1 initially, got {c_zg[:5]}"
    assert "中锅" not in c_zg[:9], f"中锅 unexpectedly already in top-9: {c_zg[:9]}"
    # Find index of `中` under `zhongguo` and `锅` under `guo`
    i_zhong = c_zg.index("中")
    c_guo, _, _ = r.candidates_for_keys(sid, "guo")
    i_guo = c_guo.index("锅")
    committed = r.commit_for_keys(sid, f"zhongguo{i_zhong + 1}{i_guo + 1}")
    assert committed == "中锅", f"Expected commit 中锅, got {committed!r}"
    after_oov, _, _ = r.candidates_for_keys(sid, "zhongguo")
    assert after_oov and after_oov[0] == "中锅", f"OOV word 中锅 failed to promote to #1: {after_oov[:5]}"
    r.destroy_session(sid)

    # 3. Cross-schema shared user_dict: switch to `songyan_flypy` and type `vsgo` (`zhong guo`) -> `中锅` should be #1!
    sid_fly = r.create_session("songyan_flypy")
    after_fly, _, _ = r.candidates_for_keys(sid_fly, "vsgo")
    assert after_fly and after_fly[0] == "中锅", (
        f"Cross-schema shared user_dict failed on songyan_flypy('vsgo'): {after_fly[:5]}"
    )
    r.destroy_session(sid_fly)
    r.finalize()
    return {
        "existing_promoted": target,
        "oov_promoted": "中锅",
        "cross_schema_flypy_top1": after_fly[0],
    }


def check_package_hygiene(pkg_dir: Path) -> dict:
    """Verify Android & iOS SchemePackageImport / SchemeSourceDependencies / LuaSandbox contracts."""
    manifest_txt = (pkg_dir / "manifest.yaml").read_text(encoding="utf-8")
    default_txt = (pkg_dir / "default.yaml").read_text(encoding="utf-8")
    listed_default = re.findall(r"(?m)^\s*-\s*schema:\s*(\S+)\s*$", default_txt)
    assert listed_default == INPUT_METHODS, f"Unexpected default input methods: {listed_default}"
    for sid in listed_default:
        assert f"- {sid}" in manifest_txt, f"manifest.yaml missing entrypoint: {sid}"

    # Ensure removed schemas do not linger in package
    for removed in ("songyan_sogou", "songyan_abc", "songyan_ziguang", "songyan_t9"):
        assert not (pkg_dir / f"{removed}.schema.yaml").exists(), f"Removed schema still exists: {removed}"

    bundled_opencc = {"s2t.json", "s2tw.json", "s2twp.json", "s2hk.json", "hk2s.json"}
    for sid in listed_default + ["songyan_en"]:
        p = pkg_dir / f"{sid}.schema.yaml"
        assert p.is_file(), f"Missing schema file: {p}"
        txt = p.read_text(encoding="utf-8")
        m_id = re.search(r"(?m)^\s*schema_id:\s*(\S+)\s*$", txt)
        assert m_id and m_id.group(1) == sid, f"schema_id mismatch in {p.name}"
        # Never place root-level __patch in *.schema.yaml (would disable AutoPatchConfigPlugin!)
        assert not re.search(r"(?m)^__patch:", txt), f"{p.name} has root-level __patch!"
        if sid not in ("songyan_en", "songyan_jyutping"):
            assert re.search(r"(?m)^keyboard_adapter_source:\s*canonical_pinyin\s*$", txt), (
                f"{sid} missing keyboard_adapter_source: canonical_pinyin"
            )
            m_alpha = re.search(r'(?m)^\s*alphabet:\s*"?([^"\n]+)"?\s*$', txt)
            assert m_alpha, f"{sid} missing speller/alphabet"
            alpha = m_alpha.group(1).strip()
            assert set(alpha).issubset(set("abcdefghijklmnopqrstuvwxyz;")), (
                f"{sid} speller/alphabet not CompactSchemaAdapter-safe: {alpha}"
            )
        elif sid == "songyan_jyutping":
            m_alpha = re.search(r'(?m)^\s*alphabet:\s*"?([^"\n]+)"?\s*$', txt)
            assert m_alpha, "songyan_jyutping missing speller/alphabet"
            assert set(m_alpha.group(1).strip()).issubset(set("abcdefghijklmnopqrstuvwxyz")), (
                f"songyan_jyutping speller/alphabet must be pure a-z: {m_alpha.group(1)}"
            )

    # Check modular dicts + opencc + lua files exist
    for rel in (
        "songyan_pinyin.dict.yaml",
        "songyan_jyutping.dict.yaml",
        "songyan_en.dict.yaml",
        "dicts/songyan_base.dict.yaml",
        "dicts/songyan_extend.dict.yaml",
        "dicts/songyan_en.dict.yaml",
        "dicts/songyan_jyutping_chars.dict.yaml",
        "songyan_base.yaml",
        "songyan_algebra.yaml",
        "songyan_symbols.yaml",
        "songyan_app_settings.yaml",
        "lua/songyan_date.lua",
        "lua/songyan_en_rank.lua",
        "lua/songyan_csw.lua",
        "lua/songyan_csw_words.lua",
        "opencc/songyan_emoji.json",
        "opencc/songyan_emoji.txt",
    ):
        assert (pkg_dir / rel).is_file(), f"Missing package asset: {rel}"

    # Check OpenCC JSON references resolve
    emoji_cfg = json.loads((pkg_dir / "opencc/songyan_emoji.json").read_text(encoding="utf-8"))
    for chain in emoji_cfg["conversion_chain"]:
        fname = chain["dict"]["file"]
        assert (pkg_dir / "opencc" / fname).is_file(), f"Missing OpenCC dict file: {fname}"
    base_txt = (pkg_dir / "songyan_base.yaml").read_text(encoding="utf-8")
    for oc in re.findall(r"(?m)^\s*opencc_config:\s*(\S+\.json)\s*$", base_txt):
        assert oc in bundled_opencc or (pkg_dir / "opencc" / oc).is_file(), f"Missing OpenCC config: {oc}"

    # Check LuaSandbox compliance (no forbidden calls in lua/*.lua)
    for lua_name in ("lua/songyan_date.lua", "lua/songyan_en_rank.lua", "lua/songyan_csw.lua", "lua/songyan_csw_words.lua"):
        lua_src = (pkg_dir / lua_name).read_text(encoding="utf-8")
        for forbidden in ("io.open", "io.popen", "os.execute", "os.remove", "os.rename", "os.getenv", "os.exit", "loadlib", "dofile"):
            assert forbidden not in lua_src, f"Sandbox-forbidden Lua call `{forbidden}` in {lua_name}"

    # Check both base and extend tables enabled by default + commented Cantonese slot + yue master dict
    # AND guarantee primary_table stays strictly free of English CSW tokens (CompactSchemaAdapter safety).
    master_dict = (pkg_dir / "songyan_pinyin.dict.yaml").read_text(encoding="utf-8")
    assert re.search(r"(?m)^\s*-\s*dicts/songyan_base\s*$", master_dict), "Missing default dicts/songyan_base import"
    assert re.search(r"(?m)^\s*-\s*dicts/songyan_extend\s*$", master_dict), "Missing default dicts/songyan_extend import"
    assert "songyan_csw_en" not in master_dict, "songyan_pinyin.dict.yaml must not pollute primary_table with CSW English tokens"
    assert "# - dicts/songyan_yue" in master_dict, "Missing commented dicts/songyan_yue Cantonese slot"
    yue_master = (pkg_dir / "songyan_pinyin_yue.dict.yaml").read_text(encoding="utf-8")
    assert re.search(r"(?m)^\s*-\s*dicts/songyan_yue\s*$", yue_master), "Missing dicts/songyan_yue import in songyan_pinyin_yue.dict.yaml"
    assert "songyan_csw_en" not in yue_master, "songyan_pinyin_yue.dict.yaml must not pollute primary_table with CSW English tokens"
    jp_master = (pkg_dir / "songyan_jyutping.dict.yaml").read_text(encoding="utf-8")
    assert "songyan_csw_en" not in jp_master, "songyan_jyutping.dict.yaml must not pollute primary_table with CSW English tokens"
    assert (pkg_dir / "dicts/songyan_yue.dict.yaml").is_file(), "Missing dicts/songyan_yue.dict.yaml"

    # CompactSchemaAdapter mathematical invariant check on primary_table syllabary tokens:
    # 1. tokenAliasLimit = 4096, foldTokenLimit = 8192, foldSpellingLimit = 500_000
    # 2. songyan_pinyin primary_table must pass isCanonicalPinyinDomainAllowingBenignExtras
    import build_csw_en_dict as _csw_mod

    canonical_py = set(_csw_mod.CANONICAL_MANDARIN_SYLLABLES)
    foldable = set("abcdefghijklmnopqrstuvwxyz")

    def _collect_table_tokens(dict_paths: list[Path]) -> set[str]:
        toks: set[str] = set()
        for dp in dict_paths:
            in_body = False
            for line in dp.read_text(encoding="utf-8").splitlines():
                if not in_body:
                    if line.strip() == "...":
                        in_body = True
                    continue
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                parts = s.split("\t")
                if len(parts) >= 2:
                    for tok in parts[1].split():
                        toks.add(tok)
        return toks

    py_tokens = _collect_table_tokens([
        pkg_dir / "dicts/songyan_base.dict.yaml",
        pkg_dir / "dicts/songyan_extend.dict.yaml",
        pkg_dir / "dicts/songyan_hotwords.dict.yaml",
    ])
    non_canonical = [
        t for t in py_tokens
        if t not in canonical_py and not (len(t) == 1 and "A" <= t <= "Z")
    ]
    assert not non_canonical, f"songyan_pinyin primary_table has non-canonical tokens breaking 9-key: {non_canonical[:10]}"
    assert len(py_tokens) <= 4096, f"songyan_pinyin tokens exceed tokenAliasLimit(4096): {len(py_tokens)}"
    py_fold_spellings = sum(1 << len(set(t.lower()) & foldable) for t in py_tokens)
    assert py_fold_spellings <= 500_000, f"songyan_pinyin exceeds foldSpellingLimit(500k): {py_fold_spellings}"

    jp_tokens = _collect_table_tokens([pkg_dir / "dicts/songyan_jyutping_chars.dict.yaml"])
    assert len(jp_tokens) <= 4096, f"songyan_jyutping tokens exceed tokenAliasLimit(4096): {len(jp_tokens)}"
    jp_fold_spellings = sum(1 << len(set(t.lower()) & foldable) for t in jp_tokens)
    assert jp_fold_spellings <= 500_000, f"songyan_jyutping exceeds foldSpellingLimit(500k): {jp_fold_spellings}"

    # Verify Jyutping dictionary weights stay <= 65000 (preventing any uint16 wrap regression)
    # and all bundled dict weights are strictly positive integers.
    jp_max_wt = 0
    for rel_dict in (
        "dicts/songyan_jyutping_chars.dict.yaml",
        "dicts/songyan_yue.dict.yaml",
        "dicts/songyan_hotwords.dict.yaml",
        "dicts/songyan_en_hotwords.dict.yaml",
    ):
        dp = pkg_dir / rel_dict
        if not dp.is_file():
            continue
        in_body = False
        for line in dp.read_text(encoding="utf-8").splitlines():
            if not in_body:
                if line.strip() == "...":
                    in_body = True
                continue
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            parts = s.split("\t")
            if len(parts) >= 3 and parts[2].strip():
                wt = int(parts[2].strip())
                assert 1 <= wt <= 65000, f"{rel_dict} weight out of uint16-safe [1, 65000]: {parts}"
                if rel_dict.endswith("songyan_jyutping_chars.dict.yaml") and wt > jp_max_wt:
                    jp_max_wt = wt

    return {
        "schemas": len(listed_default),
        "sandbox_ok": True,
        "py_tokens": len(py_tokens),
        "py_fold_spellings": py_fold_spellings,
        "jp_tokens": len(jp_tokens),
        "jp_fold_spellings": jp_fold_spellings,
        "jp_max_weight": jp_max_wt,
    }


def worker_cantonese_toggle(payload: dict) -> dict:
    """Verify optional Cantonese lexicon: OFF by default (zero compile cost), ON via translator_patch."""
    base = Path(payload["work_dir"])
    pkg = Path(payload["pkg_dir"])
    base_settings = (pkg / "songyan_app_settings.yaml").read_text(encoding="utf-8")

    # 1. Legacy app settings WITHOUT translator_patch key still deploys cleanly using songyan_pinyin
    legacy_settings = re.sub(r"(?m)^translator_patch:.*\n?", "", base_settings)
    s_leg, u_leg, l_leg = _prep_dirs(
        base, pkg, "yue_legacy", custom_files={"songyan_app_settings.yaml": legacy_settings}
    )
    r_leg = RealRime(s_leg, u_leg, l_leg)
    r_leg.deploy()
    assert not (u_leg / "build/songyan_pinyin_yue.table.bin").exists(), "Legacy settings must not compile yue table"
    sid = r_leg.create_session("songyan_pinyin")
    c_off, _, _ = r_leg.candidates_for_keys(sid, "wugai")
    assert not c_off or c_off[0] != "唔该", f"Cantonese leaked while OFF: {c_off[:5]}"
    r_leg.destroy_session(sid)
    r_leg.finalize()

    # 2. Enabled via translator_patch -> Simplified + HK Traditional + Flypy double pinyin
    on_settings = re.sub(
        r"(?m)^translator_patch:.*$",
        "translator_patch:\n  dictionary: songyan_pinyin_yue",
        base_settings,
    )
    s_on, u_on, l_on = _prep_dirs(
        base, pkg, "yue_on", custom_files={"songyan_app_settings.yaml": on_settings}
    )
    r_on = RealRime(s_on, u_on, l_on)
    r_on.deploy()
    assert (u_on / "build/songyan_pinyin_yue.table.bin").is_file(), "Enabled Cantonese must compile songyan_pinyin_yue table"

    sid_py = r_on.create_session("songyan_pinyin")
    for seq, expected in [
        ("wugai", "唔该"),
        ("dianjie", "点解"),
        ("maowenti", "冇问题"),
        ("mouwenti", "冇问题"),
        ("wodei", "我哋"),
        ("qudei", "佢哋"),
        ("qudi", "佢哋"),
        ("qudie", "佢哋"),
        ("wuhai", "唔係"),
        ("haimi", "係咪"),
        ("haidu", "喺度"),
        ("xidu", "喺度"),
        ("mieye", "乜嘢"),
        ("fanli", "返嚟"),
        ("liangnv", "靓女"),
        ("fenjiao", "瞓觉"),
        ("gaodian", "搞掂"),
        ("wangong", "搵工"),
        ("wengong", "搵工"),
        ("taixi", "睇戏"),
        ("beiwo", "畀我"),
    ]:
        cands, _, _ = r_on.candidates_for_keys(sid_py, seq)
        assert cands and cands[0] == expected, f"Cantonese full-pinyin {seq!r} expected {expected!r}, got {cands[:5]}"

    # HK Traditional (zh_hk / s2hk) converts Cantonese phrases cleanly and preserves 唔係 / 搵工
    r_on.set_option(sid_py, "simplification", False)
    r_on.set_option(sid_py, "zh_hk", True)
    for seq, expected in [
        ("wugai", "唔該"),
        ("dianjie", "點解"),
        ("maowenti", "冇問題"),
        ("wuxi", "唔係"),
        ("wengong", "揾工"),
    ]:
        cands, _, _ = r_on.candidates_for_keys(sid_py, seq)
        assert cands and cands[0] == expected, f"Cantonese HK-trad {seq!r} expected {expected!r}, got {cands[:5]}"
    r_on.destroy_session(sid_py)

    # Flypy double pinyin works identically (`wugd` = wu gai -> 唔该, `dmjp` = dian jie -> 点解, `wodw` = wo dei -> 我哋)
    sid_fly = r_on.create_session("songyan_flypy")
    c_fly_wg, _, _ = r_on.candidates_for_keys(sid_fly, "wugd")
    assert c_fly_wg and c_fly_wg[0] == "唔该", f"Cantonese Flypy 'wugd' expected '唔该', got {c_fly_wg[:5]}"
    c_fly_dj, _, _ = r_on.candidates_for_keys(sid_fly, "dmjp")
    assert c_fly_dj and c_fly_dj[0] == "点解", f"Cantonese Flypy 'dmjp' expected '点解', got {c_fly_dj[:5]}"
    c_fly_wd, _, _ = r_on.candidates_for_keys(sid_fly, "wodw")
    assert c_fly_wd and c_fly_wd[0] == "我哋", f"Cantonese Flypy 'wodw' expected '我哋', got {c_fly_wd[:5]}"
    c_fly_dw, _, _ = r_on.candidates_for_keys(sid_fly, "dw")
    assert "哋" in c_fly_dw[:5], f"Cantonese Flypy 'dw' (dei) missing '哋' in top-5: {c_fly_dw[:5]}"
    r_on.destroy_session(sid_fly)
    r_on.finalize()
    return {"cantonese_toggle_ok": True}


def _extract_allowed_packs(compiled_schema_text: str) -> list[str]:
    """Parse `songyan_lm/allowed_packs` from a librime-compiled YAML schema file."""
    m = re.search(r"(?m)^songyan_lm:\n((?:  .*\n)+)", compiled_schema_text)
    assert m, "Compiled schema missing `songyan_lm:` section"
    block = m.group(1)
    # Match either block list (`allowed_packs:\n    - cmn`) or flow list (`allowed_packs: [cmn, en]`)
    m_flow = re.search(r"(?m)^  allowed_packs:\s*\[([^\]]*)\]", block)
    if m_flow:
        return [x.strip().strip("\"'") for x in m_flow.group(1).split(",") if x.strip()]
    m_block = re.search(r"(?m)^  allowed_packs:\n((?:    - .+\n)+)", block)
    assert m_block, f"Compiled schema missing `songyan_lm/allowed_packs` in:\n{block}"
    return [ln.strip().lstrip("- ").strip().strip("\"'") for ln in m_block.group(1).splitlines() if ln.strip()]


def worker_allowed_packs_contract(payload: dict) -> dict:
    """Verify the `songyan_lm/allowed_packs` input language mask across all schemas."""
    base = Path(payload["work_dir"])
    pkg = Path(payload["pkg_dir"])
    base_settings = (pkg / "songyan_app_settings.yaml").read_text(encoding="utf-8")

    # 1. Default deploy of all schemas (Mandarin 4 + songyan_en + songyan_jyutping)
    all_custom = (
        "patch:\n"
        "  schema_list:\n"
        "    - schema: songyan_pinyin\n"
        "    - schema: songyan_flypy\n"
        "    - schema: songyan_double_pinyin\n"
        "    - schema: songyan_mspy\n"
        "    - schema: songyan_en\n"
        "    - schema: songyan_jyutping\n"
    )
    s1, u1, l1 = _prep_dirs(base, pkg, "packs_default", custom_files={"default.custom.yaml": all_custom})
    r1 = RealRime(s1, u1, l1)
    r1.deploy()
    r1.finalize()

    for sid in ("songyan_pinyin", "songyan_flypy", "songyan_double_pinyin", "songyan_mspy"):
        packs = _extract_allowed_packs((u1 / "build" / f"{sid}.schema.yaml").read_text(encoding="utf-8"))
        assert packs == ["cmn", "en"], f"{sid} default allowed_packs expected ['cmn', 'en'], got {packs}"
    en_packs = _extract_allowed_packs((u1 / "build/songyan_en.schema.yaml").read_text(encoding="utf-8"))
    assert en_packs == ["en"], f"songyan_en allowed_packs expected ['en'], got {en_packs}"
    jp_packs = _extract_allowed_packs((u1 / "build/songyan_jyutping.schema.yaml").read_text(encoding="utf-8"))
    assert jp_packs == ["cmn", "en", "yue"], f"songyan_jyutping allowed_packs expected ['cmn', 'en', 'yue'], got {jp_packs}"

    # 2. Legacy app_settings WITHOUT allowed_packs or songyan_lm_patch preserves ['cmn', 'en']
    legacy_settings = re.sub(
        r"(?ms)^songyan_lm:\n(?:  .*\n)+",
        "songyan_lm:\n  sentence_prior_weight: 0.25\n",
        base_settings,
    )
    legacy_settings = re.sub(r"(?m)^songyan_lm_patch:.*\n?", "", legacy_settings)
    s2, u2, l2 = _prep_dirs(base, pkg, "packs_legacy", app_settings=legacy_settings)
    r2 = RealRime(s2, u2, l2)
    r2.deploy()
    r2.finalize()
    leg_packs = _extract_allowed_packs((u2 / "build/songyan_pinyin.schema.yaml").read_text(encoding="utf-8"))
    assert leg_packs == ["cmn", "en"], f"Legacy settings allowed_packs expected ['cmn', 'en'], got {leg_packs}"

    # 3. Cantonese-enabled override via songyan_lm_patch unlocks ['cmn', 'en', 'yue']
    yue_settings = re.sub(
        r"(?m)^translator_patch:.*$",
        "translator_patch:\n  dictionary: songyan_pinyin_yue",
        base_settings,
    )
    yue_settings = re.sub(
        r"(?m)^songyan_lm_patch:.*$",
        "songyan_lm_patch:\n  allowed_packs: [cmn, en, yue]",
        yue_settings,
    )
    s3, u3, l3 = _prep_dirs(base, pkg, "packs_yue_on", app_settings=yue_settings)
    r3 = RealRime(s3, u3, l3)
    r3.deploy()
    r3.finalize()
    yue_packs = _extract_allowed_packs((u3 / "build/songyan_pinyin.schema.yaml").read_text(encoding="utf-8"))
    assert yue_packs == ["cmn", "en", "yue"], f"Cantonese-enabled allowed_packs expected ['cmn', 'en', 'yue'], got {yue_packs}"

    return {"default": ["cmn", "en"], "en": en_packs, "jyutping": jp_packs, "yue_override": yue_packs}


def worker_modern_en_lexicon(payload: dict) -> dict:
    """Verify 2024-2026 tech/AI/CSW English terms permanently built into dicts/songyan_en.dict.yaml."""
    base = Path(payload["work_dir"])
    pkg = Path(payload["pkg_dir"])
    s, u, l = _prep_dirs(base, pkg, "modern_en")
    r = RealRime(s, u, l)
    r.deploy()

    sid = r.create_session("songyan_pinyin")
    modern_top1 = [
        ("kubernetes", "Kubernetes"),
        ("kube", "k8s"),
        ("pytorch", "PyTorch"),
        ("deepseek", "DeepSeek"),
        ("qwen", "Qwen"),
        ("gemini", "Gemini"),
        ("claude", "Claude"),
        ("chatgpt", "ChatGPT"),
        ("cloudflare", "Cloudflare"),
        ("vercel", "Vercel"),
        ("github", "GitHub"),
        ("gitlab", "GitLab"),
        ("huggingface", "HuggingFace"),
        ("docker", "Docker"),
        ("typescript", "TypeScript"),
        ("graphql", "GraphQL"),
        ("webrtc", "WebRTC"),
        ("fastapi", "FastAPI"),
        ("vllm", "vLLM"),
        ("lora", "LoRA"),
        ("mmap", "mmap"),
        ("colab", "Colab"),
        ("cuda", "CUDA"),
        ("triton", "Triton"),
        ("langchain", "LangChain"),
        ("duckdb", "DuckDB"),
        ("terraform", "Terraform"),
        ("grafana", "Grafana"),
        ("devops", "DevOps"),
        ("monorepo", "monorepo"),
        ("refactor", "refactor"),
        ("lgtm", "LGTM"),
        ("arxiv", "arXiv"),
        ("jupyter", "Jupyter"),
        ("testflight", "TestFlight"),
        ("websocket", "WebSocket"),
        ("protobuf", "Protobuf"),
        ("passkey", "Passkey"),
        ("gguf", "GGUF"),
        ("rlhf", "RLHF"),
        ("grpo", "GRPO"),
    ]
    for seq, expected in modern_top1:
        cands, _, _ = r.candidates_for_keys(sid, seq)
        assert cands and cands[0] == expected, f"Modern EN '{seq}': expected {expected} #1, got {cands[:5]}"

    # OAuth + OAuth2 both surface cleanly on 'oauth'
    c_oauth, _, _ = r.candidates_for_keys(sid, "oauth")
    assert c_oauth[:2] == ["OAuth", "OAuth2"], f"Expected ['OAuth', 'OAuth2'], got {c_oauth[:5]}"
    # Chinese collision safety still holds
    for zh_seq, zh_exp in [("nihao", "你好"), ("zhongguo", "中国"), ("ai", "爱")]:
        c_zh, _, _ = r.candidates_for_keys(sid, zh_seq)
        assert c_zh and c_zh[0] == zh_exp, f"Chinese safety failed on '{zh_seq}': {c_zh[:5]}"
    r.destroy_session(sid)

    # Also verify standalone ABC mode (`songyan_en`)
    sid_en = r.create_session("songyan_en")
    for seq, expected in [
        ("qq", "QQ"),
        ("webrt", "WebRTC"), ("fasta", "FastAPI"), ("hugg", "HuggingFace"), ("kube", "k8s"),
        ("esim", "eSIM"), ("pptx", "PPTX"), ("xlsx", "XLSX"), ("heic", "HEIC"),
    ]:
        c_abc, _, _ = r.candidates_for_keys(sid_en, seq)
        assert expected in c_abc[:5], f"ABC '{seq}' missing {expected}: {c_abc[:5]}"
    r.destroy_session(sid_en)
    r.finalize()
    return {"modern_en_verified": len(modern_top1) + 2}


def worker_native_jyutping(payload: dict) -> dict:
    """Verify native Hong Kong Cantonese Jyutping (`songyan_jyutping`) in real librime."""
    base = Path(payload["work_dir"])
    pkg = Path(payload["pkg_dir"])
    # Both mobile importers discover input methods through the packaged default.yaml.
    s, u, l = _prep_dirs(base, pkg, "native_jyutping")
    r = RealRime(s, u, l)
    r.deploy()

    assert (u / "build/songyan_jyutping.prism.bin").is_file(), "Missing songyan_jyutping.prism.bin"
    assert (u / "build/songyan_jyutping.table.bin").is_file(), "Missing songyan_jyutping.table.bin"
    packs = _extract_allowed_packs((u / "build/songyan_jyutping.schema.yaml").read_text(encoding="utf-8"))
    assert packs == ["cmn", "en", "yue"], f"songyan_jyutping allowed_packs mismatch: {packs}"

    sid = r.create_session("songyan_jyutping")
    # Colloquial HK single-char top-1 ranking audit (regression for 您>你/拒>佢/許>去/飾>食)
    jp_single_top1 = [
        ("nei", "你"), ("keoi", "佢"), ("heoi", "去"), ("sik", "食"), ("m", "唔"),
        ("zo", "咗"), ("hai", "係"), ("ge", "嘅"), ("mou", "冇"), ("di", "啲"),
        ("je", "嘢"), ("lai", "嚟"), ("tai", "睇"), ("gong", "講"), ("bei", "畀"),
        ("faan", "返"), ("wan", "搵"), ("dim", "點"), ("ngaam", "啱"), ("zung", "仲"),
        ("go", "個"), ("mei", "未"), ("bin", "邊"), ("jat", "一"), ("ngo", "我"), ("jan", "人"),
    ]
    for seq, expected in jp_single_top1:
        cands, _, _ = r.candidates_for_keys(sid, seq)
        assert cands and cands[0] == expected, f"Jyutping single '{seq}': expected {expected!r} #1, got {cands[:5]}"

    jp_top1 = [
        ("hoenggong", "香港"),
        ("mgoi", "唔該"),
        ("doze", "多謝"),
        ("neihou", "你好"),
        ("dimgaai", "點解"),
        ("moumantai", "冇問題"),
        ("ngodei", "我哋"),
        ("odei", "我哋"),
        ("keoidei", "佢哋"),
        ("mhai", "唔係"),
        ("haidou", "喺度"),
        ("matje", "乜嘢"),
        ("bindou", "邊度"),
        ("gwongdungwaa", "廣東話"),
        ("jyutjyu", "粵語"),
        ("yutjyu", "粵語"),
        ("sikfaan", "食飯"),
        ("jamcaa", "飲茶"),
        ("faangung", "返工"),
        ("jigaa", "而家"),
        ("tingjat", "聽日"),
        # Everyday colloquial HK full sentences
        ("neisikzofaanmei", "你食咗飯未"),
        ("ngodeiheoijamcaa", "我哋去飲茶"),
        ("keoihaihoenggongjan", "佢係香港人"),
        ("gammaansikmatje", "今晚食乜嘢"),
        ("ngosoengheoihaanggaai", "我想去行街"),
        ("ngohaiukkei", "我喺屋企"),
        ("keoihaihoenggong", "佢喺香港"),
        ("dimgaaikeoimheoi", "點解佢唔去"),
        ("mgoibeingo", "唔該畀我"),
        ("neizungmeisikfaan", "你仲未食飯"),
        ("gaaudim", "搞掂"),
        ("ngaamngaam", "啱啱"),
    ]
    for seq, expected in jp_top1:
        cands, _, _ = r.candidates_for_keys(sid, seq)
        assert cands and cands[0] == expected, f"Jyutping '{seq}': expected {expected!r} #1, got {cands[:5]}"

    # Single-letter initial abbreviation (`hg` -> 香港)
    c_hg, _, _ = r.candidates_for_keys(sid, "hg")
    assert "香港" in c_hg[:5], f"Jyutping abbreviation 'hg' missing 香港: {c_hg[:5]}"

    # HK Traditional single-char priority (never beaten by Simplified variant by Unicode tie-break)
    for jp_code, trad_ch, simp_ch in [("se", "寫", "写"), ("gwok", "國", "国"), ("ce", "車", "车"), ("mun", "門", "门")]:
        c_hk, _, _ = r.candidates_for_keys(sid, jp_code)
        assert c_hk and trad_ch in c_hk[:3] and simp_ch not in c_hk[:5], (
            f"Jyutping '{jp_code}': HK Traditional '{trad_ch}' vs Simplified '{simp_ch}' failed: {c_hk[:5]}"
        )

    # Pure Jyutping must not emit spurious English CSW substring splits (`ngodei` != `我God誒`)
    c_nd, _, _ = r.candidates_for_keys(sid, "ngodei")
    assert all("God" not in x for x in c_nd[:5]), f"Jyutping 'ngodei' polluted by CSW substring: {c_nd[:5]}"

    # Mixed English input inside Jyutping
    for en_seq, en_exp in [("python", "Python"), ("github", "GitHub"), ("webrtc", "WebRTC"), ("fastapi", "FastAPI")]:
        c_en, _, _ = r.candidates_for_keys(sid, en_seq)
        assert c_en and c_en[0] == en_exp, f"Jyutping mixed EN '{en_seq}': expected {en_exp!r}, got {c_en[:5]}"

    # Shared punctuation
    r._clear_composition(sid)
    h_c, comma = r.process_key_commit(sid, ord(","))
    assert h_c and comma == "，", f"Jyutping comma expected '，', got {(h_c, comma)!r}"

    # HK Traditional -> Simplified switch via OpenCC hk2s.json
    r.set_option(sid, "simplification", True)
    c_simp, _, _ = r.candidates_for_keys(sid, "gwongdungwaa")
    assert c_simp and c_simp[0] == "广东话", f"Jyutping simplification expected '广东话', got {c_simp[:5]}"
    c_simp2, _, _ = r.candidates_for_keys(sid, "dimgaai")
    assert c_simp2 and c_simp2[0] == "点解", f"Jyutping simplification expected '点解', got {c_simp2[:5]}"

    r.destroy_session(sid)
    r.finalize()
    return {"jyutping_verified": len(jp_top1), "allowed_packs": packs}


def worker_one_breath_csw(payload: dict) -> dict:
    """Verify one-breath continuous CN+EN CSW across Full Pinyin, Flypy, Ziranma, MSPY, and Jyutping,
    strict collision safety (zero English hijack), cross-schema UserDict, and en_tag disable gate."""
    base = Path(payload["work_dir"])

    # Build a rich compact lexicon with everyday Chinese words + real lua/songyan_csw.lua
    lex = _build_fixture_lexicon()
    lex["entries"].extend([
        ["我", "wo", 150000, "char"], ["用", "yong", 80000, "char"], ["看", "kan", 80000, "char"],
        ["喝", "he", 50000, "char"], ["杯", "bei", 40000, "char"], ["喝杯", "he bei", 30000, "word"],
        ["这", "zhe", 120000, "char"], ["个", "ge", 120000, "char"], ["这个", "zhe ge", 100000, "word"],
        ["怎", "zen", 60000, "char"], ["么", "me", 60000, "char"], ["怎么", "zen me", 90000, "word"],
        ["修", "xiu", 40000, "char"], ["开", "kai", 70000, "char"], ["开个", "kai ge", 30000, "word"],
        ["发", "fa", 70000, "char"], ["段", "duan", 40000, "char"], ["写", "xie", 60000, "char"],
        ["买", "mai", 60000, "char"], ["了", "le", 150000, "char"], ["们", "men", 90000, "char"],
        ["部", "bu", 80000, "char"], ["署", "shu", 30000, "char"], ["部署", "bu shu", 40000, "word"],
        ["到", "dao", 120000, "char"], ["服", "fu", 60000, "char"], ["务", "wu", 60000, "char"],
        ["服务", "fu wu", 60000, "word"], ["部署到", "bu shu dao", 25000, "word"],
        ["不错", "bu cuo", 90000, "word"], ["妈妈", "ma ma", 90000, "word"],
        ["身体", "shen ti", 80000, "word"], ["聊天", "liao tian", 70000, "word"],
        ["出门", "chu men", 60000, "word"], ["方面", "fang mian", 80000, "word"],
        ["成都", "cheng du", 70000, "word"], ["体量", "ti liang", 1649, "word"],
        ["首尔", "shou er", 1878, "word"], ["打扰", "da rao", 1624, "word"],
        ["摆设", "bai she", 1205, "word"], ["摸着", "mo zhe", 1191, "word"],
        ["我们", "wo men", 120000, "word"], ["没有", "mei you", 120000, "word"],
        ["可以", "ke yi", 120000, "word"], ["如何", "ru he", 80000, "word"],
        ["上海", "shang hai", 90000, "word"], ["人们", "ren men", 80000, "word"],
        ["不要", "bu yao", 110000, "word"], ["不过", "bu guo", 100000, "word"],
        ["地点", "di dian", 50000, "word"], ["热点", "re dian", 50000, "word"],
        ["达到", "da dao", 70000, "word"], ["安定", "an ding", 40000, "word"],
        ["那么", "na me", 150000, "word"], ["立刻", "li ke", 50000, "word"],
        ["马克", "ma ke", 40000, "word"], ["打他", "da ta", 30000, "word"],
        ["错的", "cuo de", 1737, "word"], ["过来", "guo lai", 80000, "word"],
        ["普通", "pu tong", 60000, "word"], ["多么", "duo me", 40000, "word"],
        ["测量", "ce liang", 40000, "word"], ["可用", "ke yong", 40000, "word"],
        ["妈的", "ma de", 30000, "word"],
        ["不", "bu", 150000, "char"], ["要", "yao", 100000, "char"], ["过", "guo", 90000, "char"],
        ["可", "ke", 90000, "char"], ["以", "yi", 90000, "char"], ["有", "you", 120000, "char"],
        ["没", "mei", 100000, "char"], ["如", "ru", 80000, "char"], ["上", "shang", 100000, "char"],
        ["海", "hai", 80000, "char"], ["人", "ren", 120000, "char"], ["参", "can", 30000, "char"],
        ["慢", "man", 40000, "char"], ["安", "an", 60000, "char"], ["错", "cuo", 50000, "char"],
        ["的", "de", 300000, "char"], ["来", "lai", 100000, "char"], ["多", "duo", 100000, "char"],
    ])
    csw_pkg = base / "pkg_csw"
    compiler.write_rime_files(lex, csw_pkg, schema_dir=SCHEMA_DIR)

    all_schemas_custom = (
        "patch:\n"
        "  schema_list:\n"
        "    - schema: songyan_pinyin\n"
        "    - schema: songyan_flypy\n"
        "    - schema: songyan_double_pinyin\n"
        "    - schema: songyan_mspy\n"
        "    - schema: songyan_jyutping\n"
    )
    s, u, l = _prep_dirs(base, csw_pkg, "csw_on", custom_files={"default.custom.yaml": all_schemas_custom})
    r = RealRime(s, u, l)
    r.deploy()

    # 1. Full Pinyin one-breath CSW sentences
    sid = r.create_session("songyan_pinyin")
    csw_full_cases = [
        ("woyonggithubkandocker", "我用GitHub看Docker", "wo yong github kan docker"),
        ("woyonggithub", "我用GitHub", "wo yong github"),
        ("woyongicloud", "我用iCloud", "wo yong icloud"),
        ("fageimessage", "发个iMessage", "fa ge imessage"),
        ("hebeilatte", "喝杯latte", "he bei latte"),
        ("zhegebugzenmexiu", "这个bug怎么修", "zhe ge bug zen me xiu"),
        ("xiubug", "修bug", "xiu bug"),
        ("kaigemeeting", "开个meeting", "kai ge meeting"),
        ("faduanemail", "发段email", "fa duan email"),
        ("woyongpython", "我用Python", "wo yong python"),
        # Syllable-boundary overlap regressions (`bush` must not steal `bu shu` from `部署`)
        ("bushudaoaws", "部署到AWS", "bu shu dao aws"),
        ("yongdockerbushufuwu", "用Docker部署服务", "yong docker bu shu fu wu"),
        ("yonggitpull", "用Git pull", "yong git pull"),
    ]
    for seq, expected, exp_preedit in csw_full_cases:
        cands, _, preedit = r.candidates_for_keys(sid, seq)
        assert cands and cands[0] == expected, f"CSW full '{seq}': expected {expected!r} #1, got {cands[:5]}"
        assert preedit == exp_preedit, f"CSW preedit '{seq}': expected {exp_preedit!r}, got {preedit!r}"

    # OpenCC Traditional (`zht=true`) flows cleanly over CSW candidates
    r.set_option(sid, "zht", True)
    c_zht_csw, _, _ = r.candidates_for_keys(sid, "zhegebugzenmexiu")
    assert c_zht_csw and c_zht_csw[0] == "這個bug怎麼修", f"CSW zht failed: {c_zht_csw[:5]}"
    r.set_option(sid, "zht", False)

    # 2-letter Mandarin abbreviation hijack guard (regression for en_initial_quality=1.2 bug)
    for abbr, exp_zh in [("by", "不要"), ("bc", "不错"), ("mm", "妈妈"), ("st", "身体"), ("lt", "聊天"), ("cm", "出门"), ("fm", "方面"), ("cd", "成都")]:
        c_ab, _, _ = r.candidates_for_keys(sid, abbr)
        assert c_ab and c_ab[0] == exp_zh, f"2-letter abbr '{abbr}' hijacked: expected {exp_zh!r}, got {c_ab[:5]}"

    # Anchored preedit_format keeps English `lue`/`nv` clean while preserving Chinese `lü`/`lüe`
    _, _, p_blue = r.candidates_for_keys(sid, "blue")
    _, _, p_lvse = r.candidates_for_keys(sid, "lvse")
    _, _, p_lve = r.candidates_for_keys(sid, "shenglve")
    assert p_blue == "blue", f"English 'blue' preedit mangled: {p_blue!r}"
    assert p_lvse == "lü se", f"Chinese 'lvse' preedit broken: {p_lvse!r}"
    assert p_lve == "sheng lüe", f"Chinese 'shenglve' preedit broken: {p_lve!r}"

    # Zero single-letter abbrev leak (`g` must NOT emit GitHub)
    c_g, _, _ = r.candidates_for_keys(sid, "g")
    assert "GitHub" not in c_g[:9], f"Single-letter abbrev 'g' polluted by CSW: {c_g[:9]}"

    # 2. Strict Chinese collision safety (100% Chinese #1, zero English hijack)
    collision_guard = [
        "he", "can", "you", "an", "man", "shanghai", "women", "renmen", "meiyou",
        "keyi", "ruhe", "key", "buy", "did", "dad", "red", "and", "name", "like", "make", "data",
    ]
    for seq in collision_guard:
        c_zh, _, _ = r.candidates_for_keys(sid, seq)
        assert c_zh and not c_zh[0].isascii(), (
            f"CSW collision hijack on '{seq}': expected Chinese #1, got {c_zh[:5]}"
        )

    # 3. Cross-schema UserDict learning for mixed CSW phrase
    committed = r.commit_for_keys(sid, "woyonggithub1")
    assert committed == "我用GitHub", f"Expected commit '我用GitHub', got {committed!r}"
    r.destroy_session(sid)

    # 4. Double Pinyin (Flypy / Ziranma / MSPY) one-breath CSW + Double-Pinyin collision safety
    sid_fly = r.create_session("songyan_flypy")
    for seq, expected in [
        ("woysgithubkjdocker", "我用GitHub看Docker"),
        ("woysgithub", "我用GitHub"),
        ("vegebugzfmexq", "这个bug怎么修"),
        ("hebwlatte", "喝杯latte"),
        ("kdgemeeting", "开个meeting"),
        ("fadremail", "发段email"),
        ("code", "错的"),
        ("till", "体量"),
        ("move", "摸着"),
        ("gold", "过来"),
        ("puts", "普通"),
        ("dome", "多么"),
        ("cell", "测量"),
        ("keys", "可用"),
        ("made", "妈的"),
    ]:
        cands, _, _ = r.candidates_for_keys(sid_fly, seq)
        assert cands and cands[0] == expected, f"Flypy '{seq}': expected {expected!r} #1, got {cands[:5]}"
    r.destroy_session(sid_fly)

    sid_zrm = r.create_session("songyan_double_pinyin")
    for seq, expected in [
        ("woysgithubkjdocker", "我用GitHub看Docker"),
        ("uber", "首尔"),
        ("dark", "打扰"),
        ("blue", "摆设"),
        ("code", "错的"),
    ]:
        c_zrm, _, _ = r.candidates_for_keys(sid_zrm, seq)
        assert c_zrm and c_zrm[0] == expected, f"Ziranma '{seq}' failed: expected {expected!r}, got {c_zrm[:5]}"
    r.destroy_session(sid_zrm)

    sid_ms = r.create_session("songyan_mspy")
    for seq, expected in [("woysgithubkjdocker", "我用GitHub看Docker"), ("fadremail", "发段email")]:
        c_ms, _, _ = r.candidates_for_keys(sid_ms, seq)
        assert c_ms and c_ms[0] == expected, f"MSPY CSW '{seq}' failed: {c_ms[:5]}"
    r.destroy_session(sid_ms)

    # 5. Cantonese Jyutping one-breath CSW
    sid_jp = r.create_session("songyan_jyutping")
    for seq, expected in [("ngojungdocker", "我用Docker"), ("hoenggonglatte", "香港latte")]:
        c_jp, _, _ = r.candidates_for_keys(sid_jp, seq)
        assert c_jp and c_jp[0] == expected, f"Jyutping CSW '{seq}' failed: {c_jp[:5]}"
    r.destroy_session(sid_jp)
    r.finalize()

    # 6. en_tag: songyan_en_disabled cleanly disables CSW English candidates too
    off_settings = (csw_pkg / "songyan_app_settings.yaml").read_text(encoding="utf-8").replace(
        "en_tag: abc", "en_tag: songyan_en_disabled"
    )
    s2, u2, l2 = _prep_dirs(base, csw_pkg, "csw_off", app_settings=off_settings)
    r2 = RealRime(s2, u2, l2)
    r2.deploy()
    sid2 = r2.create_session("songyan_pinyin")
    c_py_off, _, _ = r2.candidates_for_keys(sid2, "python")
    c_csw_off, _, _ = r2.candidates_for_keys(sid2, "woyonggithub")
    c_zh_ok, _, _ = r2.candidates_for_keys(sid2, "nihao")
    assert "Python" not in c_py_off[:5], f"en_tag disabled leaked Python: {c_py_off[:5]}"
    assert all(not re.search(r"[A-Za-z]", x) for x in c_csw_off[:5]), f"en_tag disabled leaked CSW: {c_csw_off[:5]}"
    assert c_zh_ok and c_zh_ok[0] == "你好", f"en_tag disabled broke Chinese: {c_zh_ok[:5]}"
    r2.destroy_session(sid2)
    r2.finalize()

    return {
        "csw_full_verified": len(csw_full_cases),
        "collision_guard_verified": len(collision_guard),
        "csw_gate_disabled_ok": True,
    }


def worker_csw_adversarial_regressions(payload: dict) -> dict:
    """Round 2 adversarial regressions for `songyan_csw.lua`, `songyan_jyutping`,
    and `compile_rime_dict.py`:
      - Partial confirmation (`seg.start > 0`)
      - Apostrophe delimiters across Full Pinyin / Flypy / MSPY / Jyutping (`xi'an'github` -> `西安GitHub`)
      - MSPY `;` (`ing`) CSW (`q;ysgithub` -> `请用GitHub`)
      - Exact 2-letter Double Pinyin validation for even-length non-priority words (`woysstripe`)
      - Trailing incomplete pinyin stability (`woyonggithubk`, `woyonggithubkand`) + Backspace + `gith` guard
      - Fuzzy Pinyin ON (all 11 pairs) + CSW (`fuigithub`, `shonggeemail`, `anzuangdocker`, `cuangjiangithub`)
      - 20-50 char long-sentence stress & latency gate (P99 < 3.0ms, MAX < 10.0ms)
      - 2024-2026 CSW vocabulary + `GIBBERISH_FRAGMENT_BLOCKLIST` (`gemini` -> `Gemini`, `zuoyigedemo`)
      - Jyutping colloquial Cantonese (`ni` -> `呢`, `heoijambuilatte`, `ngo'jung'github`)
    """
    base = Path(payload["work_dir"])

    lex = _build_fixture_lexicon()
    lex["entries"].extend([
        ["我", "wo", 150000, "char"], ["用", "yong", 80000, "char"], ["看", "kan", 80000, "char"],
        ["可", "ke", 90000, "char"], ["到", "dao", 120000, "char"], ["请", "qing", 90000, "char"],
        ["明", "ming", 80000, "char"], ["天", "tian", 90000, "char"], ["开", "kai", 70000, "char"],
        ["个", "ge", 120000, "char"], ["一", "yi", 150000, "char"], ["这", "zhe", 120000, "char"],
        ["怎", "zen", 60000, "char"], ["么", "me", 60000, "char"], ["修", "xiu", 40000, "char"],
        ["西", "xi", 70000, "char"], ["安", "an", 60000, "char"], ["做", "zuo", 80000, "char"],
        ["赶", "gan", 50000, "char"], ["下", "xia", 90000, "char"], ["配", "pei", 50000, "char"],
        ["置", "zhi", 50000, "char"], ["喝", "he", 50000, "char"], ["杯", "bei", 40000, "char"],
        ["发", "fa", 70000, "char"], ["条", "tiao", 50000, "char"], ["回", "hui", 80000, "char"],
        ["送", "song", 60000, "char"], ["装", "zhuang", 50000, "char"], ["创", "chuang", 50000, "char"],
        ["建", "jian", 60000, "char"], ["使", "shi", 70000, "char"], ["的", "de", 300000, "char"],
        ["不", "bu", 150000, "char"], ["够", "gou", 50000, "char"], ["啊", "a", 60000, "char"],
        ["牛", "niu", 50000, "char"], ["奶", "nai", 40000, "char"], ["飞", "fei", 50000, "char"],
        ["机", "ji", 60000, "char"], ["苹", "ping", 40000, "char"], ["果", "guo", 50000, "char"],
        ["上", "shang", 100000, "char"], ["海", "hai", 80000, "char"], ["活", "huo", 60000, "char"],
        ["我用", "wo yong", 60000, "word"], ["请用", "qing yong", 50000, "word"],
        ["明天", "ming tian", 80000, "word"], ["开个", "kai ge", 30000, "word"],
        ["一个", "yi ge", 120000, "word"], ["这个", "zhe ge", 100000, "word"],
        ["怎么", "zen me", 90000, "word"], ["西安", "xi an", 70000, "word"],
        ["做一个", "zuo yi ge", 50000, "word"], ["赶一下", "gan yi xia", 40000, "word"],
        ["配置", "pei zhi", 60000, "word"], ["喝杯", "he bei", 30000, "word"],
        ["发一条", "fa yi tiao", 40000, "word"], ["安装", "an zhuang", 60000, "word"],
        ["创建", "chuang jian", 60000, "word"], ["使用", "shi yong", 80000, "word"],
        ["送个", "song ge", 30000, "word"], ["一个不够", "yi ge bu gou", 5000, "word"],
        ["看到", "kan dao", 70000, "word"], ["牛奶", "niu nai", 50000, "word"],
        ["飞机", "fei ji", 60000, "word"], ["苹果", "ping guo", 70000, "word"],
        ["上海", "shang hai", 90000, "word"], ["生活", "sheng huo", 80000, "word"],
    ])
    pkg = base / "pkg_csw_r2"
    compiler.write_rime_files(lex, pkg, schema_dir=SCHEMA_DIR)

    # Verify GIBBERISH_FRAGMENT_BLOCKLIST removes low-freq fragments on full-scale compilation
    fake_full = {"entries": [
        ["个迷你", "ge mi ni", 21, "word"],
        ["噶么", "ga me", 32, "word"],
        ["用命令行", "yong ming ling hang", 36, "word"],
        ["股股份", "gu gu fen", 416, "word"],
        *[[f"词{i}", "ci", 100, "word"] for i in range(10_005)],
    ]}
    blk_pkg = base / "pkg_blk_check"
    compiler.write_rime_files(fake_full, blk_pkg, schema_dir=SCHEMA_DIR)
    blk_txt = (blk_pkg / "dicts/songyan_base.dict.yaml").read_text(encoding="utf-8")
    for blocked in ("个迷你\tge mi ni\t", "噶么\tga me\t", "用命令行\tyong ming ling hang\t", "股股份\tgu gu fen\t"):
        assert blocked not in blk_txt, f"Blocked gibberish fragment leaked into compiled dict: {blocked!r}"

    all_schemas = (
        "patch:\n"
        "  schema_list:\n"
        "    - schema: songyan_pinyin\n"
        "    - schema: songyan_flypy\n"
        "    - schema: songyan_double_pinyin\n"
        "    - schema: songyan_mspy\n"
        "    - schema: songyan_jyutping\n"
    )
    s, u, l = _prep_dirs(base, pkg, "r2_default", custom_files={"default.custom.yaml": all_schemas})
    r = RealRime(s, u, l)
    r.deploy()

    # 1. Partial confirmation (`seg.start > 0`)
    sid = r.create_session("songyan_pinyin")
    r._clear_composition(sid)
    r._simulate_keys(sid, b"woyonggithubkandocker")
    c_full, _, _ = r.candidates_for_keys(sid, "woyonggithubkandocker")
    assert c_full and c_full[0] == "我用GitHub看Docker", f"Full CSW failed: {c_full[:5]}"
    idx_wy = next((i for i, c in enumerate(c_full) if c == "我用"), None)
    assert idx_wy is not None, f"Expected partial '我用' in candidates: {c_full[:9]}"
    r._process_key(sid, ord("1") + idx_wy, 0)
    ctx = _rime_init_struct(RimeContext())
    rem_cands: list[str] = []
    if r._get_context(sid, C.byref(ctx)):
        for i in range(ctx.menu.num_candidates):
            if ctx.menu.candidates[i].text:
                rem_cands.append(ctx.menu.candidates[i].text.decode("utf-8"))
        r._free_context(C.byref(ctx))
    assert rem_cands and rem_cands[0] == "GitHub看Docker", (
        f"Partial confirm seg.start>0 failed: {rem_cands[:5]}"
    )

    # 2. Apostrophe delimiters + abbreviated-phrase quality dominance (`yi'ge'bug` beats `一个不够`)
    apos_cases = [
        ("wo'yong'github", "我用GitHub"),
        ("xi'an'github", "西安GitHub"),
        ("yi'ge'bug", "一个bug"),
        ("yigebug", "一个bug"),
        ("wo'yong'git'pull", "我用Git pull"),
        ("wo'yong'github'", "我用GitHub"),
        ("zhe'ge'bug'zen'me'xiu", "这个bug怎么修"),
    ]
    for seq, expected in apos_cases:
        cands, _, _ = r.candidates_for_keys(sid, seq)
        assert cands and cands[0] == expected, f"Apostrophe CSW {seq!r}: expected {expected!r}, got {cands[:5]}"

    # 3. Trailing incomplete pinyin initial stability + Backspace + standalone `gith` guard
    c_k, _, _ = r.candidates_for_keys(sid, "woyonggithubk")
    assert c_k and c_k[0].startswith("我用GitHub"), f"Trailing initial 'woyonggithubk' collapsed: {c_k[:5]}"
    c_kd, _, _ = r.candidates_for_keys(sid, "woyonggithubkand")
    assert c_kd and c_kd[0].startswith("我用GitHub看"), f"Trailing initial 'woyonggithubkand' collapsed: {c_kd[:5]}"
    c_gith, _, _ = r.candidates_for_keys(sid, "gith")
    assert c_gith and c_gith[0] == "GitHub", f"Standalone English prefix 'gith' hijacked: {c_gith[:5]}"

    # Backspace from `woyonggithubkan` back to `woyonggithub` stays stable
    r._clear_composition(sid)
    r._simulate_keys(sid, b"woyonggithubkan")
    for _ in range(3):
        r._process_key(sid, 0xFF08, 0)  # XK_BackSpace
    ctx_bs = _rime_init_struct(RimeContext())
    bs_top = ""
    if r._get_context(sid, C.byref(ctx_bs)):
        if ctx_bs.menu.num_candidates > 0 and ctx_bs.menu.candidates[0].text:
            bs_top = ctx_bs.menu.candidates[0].text.decode("utf-8")
        r._free_context(C.byref(ctx_bs))
    assert bs_top == "我用GitHub", f"Backspace stability failed: got {bs_top!r}"

    # 4. 2024-2026 tech & netizen CSW vocabulary
    modern_csw = [
        ("zuoyigedemo", "做一个demo"),
        ("ganyixiaddl", "赶一下DDL"),
        ("peizhicdn", "配置CDN"),
        ("fayitiaorednote", "发一条RedNote"),
        ("hebeimatcha", "喝杯matcha"),
        ("yongdockercompose", "用Docker compose"),
        ("yongmlx", "用MLX"),
        ("gemini", "Gemini"),
        ("siri", "Siri"),
        ("dify", "Dify"),
        ("jira", "Jira"),
    ]
    for seq, expected in modern_csw:
        cands, _, _ = r.candidates_for_keys(sid, seq)
        assert cands and cands[0] == expected, f"Modern CSW {seq!r}: expected {expected!r}, got {cands[:5]}"

    # 5. Long-sentence stress & latency torture (20-50 chars, zero exponential blowup)
    stress_seqs = [
        "woyonggithubkandockerhepythonbushudaovercel",
        "woyongcursorxiepythonyongdockerhegithubbushuaws",
        "woyonggithubkandockerhepythonbushudaocloudflaree",
        "woyonggithubkandockerhepythonbushudaocloudflarexyz",
        "asdfghjklqwertyuiopzxcvbnmasdfghjklqwertyuiop",
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "wobugloggitapicodeappwebtestpassfailgoodnice",
    ]
    timings_ms: list[float] = []
    for seq in stress_seqs:
        r.candidates_for_keys(sid, seq, use_set_input=True)
        for _ in range(10):
            r._clear_composition(sid)
            t0 = time.perf_counter()
            r._set_input(sid, seq.encode())
            ctx_t = _rime_init_struct(RimeContext())
            if r._get_context(sid, C.byref(ctx_t)):
                r._free_context(C.byref(ctx_t))
            timings_ms.append((time.perf_counter() - t0) * 1000.0)
    timings_ms.sort()
    p99_ms = timings_ms[int(len(timings_ms) * 0.99)]
    max_ms = timings_ms[-1]
    assert p99_ms < 3.0 and max_ms < 10.0, f"CSW stress latency too high: P99={p99_ms:.2f}ms MAX={max_ms:.2f}ms"
    r.destroy_session(sid)

    # 6. Double Pinyin: Flypy even-length non-priority CSW + apostrophe, MSPY `;` (`ing`) CSW
    sid_fly = r.create_session("songyan_flypy")
    for seq, expected in [
        ("woysstripe", "我用stripe"),
        ("woysnextjs", "我用NextJS"),
        ("woysgguf", "我用GGUF"),
        ("wo'ys'github", "我用GitHub"),
    ]:
        c_fly, _, _ = r.candidates_for_keys(sid_fly, seq)
        assert c_fly and c_fly[0] == expected, f"Flypy R2 {seq!r}: expected {expected!r}, got {c_fly[:5]}"
    r.destroy_session(sid_fly)

    sid_ms = r.create_session("songyan_mspy")
    for seq, expected in [
        ("q;ysgithub", "请用GitHub"),
        ("m;tmklgemeeting", "明天开个meeting"),
        ("q;'ys'github", "请用GitHub"),
    ]:
        c_ms, _, _ = r.candidates_for_keys(sid_ms, seq, use_set_input=True)
        assert c_ms and c_ms[0] == expected, f"MSPY R2 {seq!r}: expected {expected!r}, got {c_ms[:5]}"
    r.destroy_session(sid_ms)

    # 7. Jyutping colloquial Cantonese (`ni` -> `呢`) + apostrophe CSW
    sid_jp = r.create_session("songyan_jyutping")
    for seq, expected in [
        ("ni", "呢"),
        ("nigo", "呢個"),
        ("mgoibongngotaihaa", "唔該幫我睇下"),
        ("heoijambuilatte", "去飲杯latte"),
        ("hoigomeeting", "開個meeting"),
        ("maaigoipad", "買個iPad"),
        ("ngo'jung'github", "我用GitHub"),
    ]:
        c_jp, _, _ = r.candidates_for_keys(sid_jp, seq)
        assert c_jp and c_jp[0] == expected, f"Jyutping R2 {seq!r}: expected {expected!r}, got {c_jp[:5]}"
    r.destroy_session(sid_jp)
    r.finalize()

    # 8. Fuzzy Pinyin ON (all 11 presets) + CSW + zero pure-Chinese hijack
    base_settings = (pkg / "songyan_app_settings.yaml").read_text(encoding="utf-8")
    all_fuzzy = (
        "fuzzy_algebra:\n"
        "  __include: songyan_algebra:/fuzzy_empty\n"
        "  __patch:\n"
        "    - songyan_algebra:/patch_fuzzy_zh_z\n"
        "    - songyan_algebra:/patch_fuzzy_ch_c\n"
        "    - songyan_algebra:/patch_fuzzy_sh_s\n"
        "    - songyan_algebra:/patch_fuzzy_n_l\n"
        "    - songyan_algebra:/patch_fuzzy_r_l\n"
        "    - songyan_algebra:/patch_fuzzy_f_h\n"
        "    - songyan_algebra:/patch_fuzzy_an_ang\n"
        "    - songyan_algebra:/patch_fuzzy_en_eng\n"
        "    - songyan_algebra:/patch_fuzzy_in_ing\n"
        "    - songyan_algebra:/patch_fuzzy_ian_iang\n"
        "    - songyan_algebra:/patch_fuzzy_uan_uang\n"
    )
    fuzzy_settings = re.sub(
        r"fuzzy_algebra:\n  __include: songyan_algebra:/fuzzy_empty\n  __patch: \[\]",
        all_fuzzy.rstrip(),
        base_settings,
    )
    sf, uf, lf = _prep_dirs(base, pkg, "r2_fuzzy_on", app_settings=fuzzy_settings)
    rf = RealRime(sf, uf, lf)
    rf.deploy()
    sid_f = rf.create_session("songyan_pinyin")
    for seq, want in [
        ("zegebugzengmexiu", "这个bug怎么修"),
        ("siyongdocker", "使用Docker"),
        ("anzuangdocker", "安装Docker"),
        ("cuangjiangithub", "创建GitHub"),
        ("fuigithub", "回GitHub"),
        ("shonggeemail", "送个email"),
    ]:
        cf, _, _ = rf.candidates_for_keys(sid_f, seq)
        assert cf and cf[0] == want, f"Fuzzy CSW {seq!r}: expected {want!r}, got {cf[:5]}"
    for zh_seq in ("zenme", "zengme", "shenghuo", "niunai", "feiji", "pingguo", "shanghai"):
        cz, _, _ = rf.candidates_for_keys(sid_f, zh_seq)
        assert cz and not re.search(r"[A-Za-z]", cz[0]), f"Fuzzy pure ZH {zh_seq!r} hijacked: {cz[:5]}"
    rf.destroy_session(sid_f)
    rf.finalize()

    return {
        "p99_ms": round(p99_ms, 2),
        "max_ms": round(max_ms, 2),
        "apos_verified": len(apos_cases),
        "modern_csw_verified": len(modern_csw),
        "fuzzy_csw_verified": 6,
    }


def worker_neibianju_heteronym_regression(payload: dict) -> dict:
    """Regression test for production `neibianju` (`内边距` vs `那边距`) bug:
    verifies synthetic 1%-floor secondary heteronym demotion (`那/nei`, `的/di`, `和/hu`, `说/yue`, `说/shui`)
    and modern UI/dev multi-char weights so `内边距` ranks strictly #1 above `那边距`."""
    base = Path(payload["work_dir"])

    # Construct a lexicon reproducing exact raw frequencies from v4_lexicon_standard.json
    lex = {
        "entries": [
            ["的", "de", 1891616, "char"],
            ["的", "di", 19007, "char"],
            ["和", "he", 618027, "char"],
            ["和", "hu", 6221, "char"],
            ["和", "huo", 6221, "char"],
            ["那", "na", 343904, "char"],
            ["那", "nei", 3459, "char"],
            ["那", "ne", 3459, "char"],
            ["那", "nai", 3459, "char"],
            ["说", "shuo", 288307, "char"],
            ["说", "yue", 2965, "char"],
            ["说", "shui", 7885, "char"],
            ["内", "nei", 45596, "char"],
            ["外", "wai", 60000, "char"],
            ["边", "bian", 50000, "char"],
            ["距", "ju", 25000, "char"],
            ["地", "di", 120000, "char"],
            ["第", "di", 90000, "char"],
            ["月", "yue", 80000, "char"],
            ["水", "shui", 50363, "char"],
            ["谁", "shei", 37367, "char"],
            ["谁", "shui", 19949, "char"],
            ["万", "wan", 55155, "char"],
            ["万", "mo", 554, "char"],
            ["没", "mei", 250000, "char"],
            ["没", "mo", 50000, "char"],
            ["莫", "mo", 18000, "char"],
            ["摸", "mo", 12000, "char"],
            ["了", "le", 1584902, "char"],
            ["了", "liao", 62015, "char"],
            ["料", "liao", 18000, "char"],
            ["聊", "liao", 15000, "char"],
            ["都", "dou", 220000, "char"],
            ["都", "du", 32000, "char"],
            ["度", "du", 18000, "char"],
            ["读", "du", 15000, "char"],
            ["着", "zhe", 120000, "char"],
            ["着", "zhuo", 15000, "char"],
            ["卓", "zhuo", 9000, "char"],
            ["桌", "zhuo", 8000, "char"],
            ["卡", "ka", 40000, "char"],
            ["卡", "qia", 12000, "char"],
            ["恰", "qia", 8000, "char"],
            ["呢", "ne", 250000, "char"],
            ["呢", "ni", 15000, "char"],
            ["你", "ni", 600000, "char"],
            ["拟", "ni", 9000, "char"],
            ["数", "shu", 60000, "char"],
            ["数", "shuo", 4000, "char"],
            ["硕", "shuo", 3000, "char"],
            ["阿", "a", 50000, "char"],
            ["阿", "e", 6000, "char"],
            ["额", "e", 25000, "char"],
            ["俄", "e", 10000, "char"],
            ["区", "qu", 40000, "char"],
            ["区", "ou", 5000, "char"],
            ["偶", "ou", 15000, "char"],
            ["欧", "ou", 12000, "char"],
            ["个", "ge", 150000, "char"],
            ["这", "zhe", 387228, "char"],
            ["这", "zhei", 39, "char"],
            ["边距", "bian ju", 67, "word"],
            ["内边距", "nei bian ju", 21, "word"],
            ["外边距", "wai bian ju", 25, "word"],
            ["那边", "na bian", 16399, "word"],
            ["这边", "zhe bian", 16709, "word"],
            # Include calibrated UI/spoken phrases as emitted for full-scale lexicons
            *[[w, py, wt, "word"] for w, py, wt in (
                ("内边距", "nei bian ju", 5000),
                ("外边距", "wai bian ju", 5000),
                ("边距", "bian ju", 2500),
                ("那边", "nei bian", 150),
                ("这边", "zhei bian", 200),
                ("说服", "shui fu", 1500),
                ("关卡", "guan ka", 1500),
                ("落枕", "lao zhen", 600),
                ("了解", "liao jie", 25000),
                ("没收", "mo shou", 1500),
                ("都市", "du shi", 3500),
                ("着装", "zhuo zhuang", 1200),
                ("卡壳", "qia ke", 800),
                ("阿谀", "e yu", 600),
                ("万俟", "mo qi", 200),
            )],
        ]
    }
    pkg = base / "pkg_neibianju"
    compiler.write_rime_files(lex, pkg, schema_dir=SCHEMA_DIR)

    # Verify compiled base dict demoted all synthetic 1%-floor / literary secondary heteronyms to <= 5
    # and moderately capped EM-overinflated readings (了/liao, 没/mo, 都/du, 着/zhuo, 卡/qia).
    weights: dict[tuple[str, str], int] = {}
    for line in (pkg / "dicts/songyan_base.dict.yaml").read_text(encoding="utf-8").splitlines():
        p = line.split("\t")
        if len(p) >= 3 and p[2].isdigit():
            weights[(p[0], p[1])] = int(p[2])
    for key in (
        ("那", "nei"), ("那", "ne"), ("那", "nai"), ("的", "di"), ("和", "hu"), ("和", "huo"),
        ("说", "yue"), ("说", "shui"), ("万", "mo"), ("数", "shuo"), ("阿", "e"), ("区", "ou"), ("呢", "ni"),
    ):
        assert weights.get(key, 999) <= compiler.SECONDARY_HETERONYM_MAX_WEIGHT, (
            f"Secondary heteronym {key} was not demoted: W={weights.get(key)}"
        )
    for key, cap in compiler.MODERATE_SECONDARY_HETERONYM_CAPS.items():
        assert weights.get(key, 999999) <= cap, (
            f"Moderate heteronym {key} exceeded cap {cap}: W={weights.get(key)}"
        )
    # Primary readings must remain untouched
    assert weights[("那", "na")] > 100_000, f"Primary 那/na unexpectedly demoted: {weights[('那', 'na')]}"
    assert weights[("谁", "shei")] > 10_000, f"Primary 谁/shei unexpectedly demoted: {weights[('谁', 'shei')]}"

    s, u, l = _prep_dirs(base, pkg, "run_neibianju")
    r = RealRime(s, u, l)
    r.deploy()

    sid = r.create_session("songyan_pinyin")
    c_nbj, _, _ = r.candidates_for_keys(sid, "neibianju")
    assert c_nbj and c_nbj[0] == "内边距", f"neibianju expected '内边距' #1, got {c_nbj[:5]}"
    assert "那边距" not in c_nbj[:3], f"neibianju still surfaced '那边距' near top: {c_nbj[:5]}"

    c_wbj, _, _ = r.candidates_for_keys(sid, "waibianju")
    assert c_wbj and c_wbj[0] == "外边距", f"waibianju expected '外边距' #1, got {c_wbj[:5]}"

    c_nb, _, _ = r.candidates_for_keys(sid, "neibian")
    assert c_nb and c_nb[0] == "那边", f"Spoken 'neibian' expected '那边' #1, got {c_nb[:5]}"

    c_zb, _, _ = r.candidates_for_keys(sid, "zheibian")
    assert c_zb and c_zb[0] == "这边", f"Spoken 'zheibian' expected '这边' #1, got {c_zb[:5]}"

    c_di, _, _ = r.candidates_for_keys(sid, "di")
    assert c_di and c_di[0] in ("地", "第") and "的" not in c_di[:2], f"'di' hijacked by 的: {c_di[:5]}"

    c_yue, _, _ = r.candidates_for_keys(sid, "yue")
    assert c_yue and c_yue[0] == "月", f"'yue' hijacked by 说: {c_yue[:5]}"

    c_shui, _, _ = r.candidates_for_keys(sid, "shui")
    assert c_shui and c_shui[0] == "水", f"'shui' hijacked by 说: {c_shui[:5]}"

    for seq, banned_top1 in [("liao", "了"), ("mo", "没"), ("mo", "万"), ("du", "都"), ("zhuo", "着"), ("qia", "卡")]:
        c_h, _, _ = r.candidates_for_keys(sid, seq)
        assert c_h and c_h[0] != banned_top1, f"'{seq}' still hijacked by {banned_top1}: {c_h[:5]}"
    c_ni, _, _ = r.candidates_for_keys(sid, "ni")
    assert c_ni and c_ni[0] == "你" and "呢" not in c_ni[:2], f"'ni' polluted by 呢: {c_ni[:5]}"
    c_ou, _, _ = r.candidates_for_keys(sid, "ou")
    assert c_ou and c_ou[0] == "偶" and "区" not in c_ou[:2], f"'ou' polluted by 区: {c_ou[:5]}"

    for seq, expected in [
        ("shuifu", "说服"), ("guanka", "关卡"), ("laozhen", "落枕"),
        ("liaojie", "了解"), ("moshou", "没收"), ("dushi", "都市"),
        ("zhuozhuang", "着装"), ("qiake", "卡壳"), ("eyu", "阿谀"), ("moqi", "万俟"),
    ]:
        c_sp, _, _ = r.candidates_for_keys(sid, seq)
        assert c_sp and c_sp[0] == expected, f"Spoken heteronym '{seq}' expected {expected!r} #1, got {c_sp[:5]}"
    r.destroy_session(sid)

    # Also verify Flypy double pinyin (`nwbmju` = nei bian ju -> 内边距)
    sid_fly = r.create_session("songyan_flypy")
    c_fly_nbj, _, _ = r.candidates_for_keys(sid_fly, "nwbmju")
    assert c_fly_nbj and c_fly_nbj[0] == "内边距", f"Flypy 'nwbmju' expected '内边距' #1, got {c_fly_nbj[:5]}"
    r.destroy_session(sid_fly)
    r.finalize()

    return {"neibianju_top1": c_nbj[0], "flypy_top1": c_fly_nbj[0], "demoted_verified": 8}


def _compact_csw_fixture(pkg: Path) -> str:
    """Compile a real 14-key prism using the same groups for Chinese and English."""
    name = "keyboard_0123456789abcdef0123_14"
    alphabet = "abcdefghijklmnopqrstuvwxyz"
    folded = "abcdedggujjlmbooqeatucqztz"
    rules = "\n".join(f"    - derive/{a}/{b}/" for a, b in zip(alphabet, folded) if a != b)
    (pkg / f"{name}_songyan_en.schema.yaml").write_text(f"""
schema: {{schema_id: {name}_songyan_en, name: English, version: "1"}}
engine: {{processors: [speller], segmentors: [abc_segmentor], translators: [table_translator]}}
speller:
  alphabet: {alphabet}
  algebra: [xlit/{alphabet}/{folded}/]
translator: {{dictionary: songyan_en, prism: {name}_songyan_en, enable_user_dict: false}}
""", encoding="utf-8")
    (pkg / f"{name}.schema.yaml").write_text(f"""
schema: {{schema_id: {name}, name: Compact, version: "1", dependencies: [{name}_songyan_en]}}
keyboard_adapter: {{adapter_schema: {name}, source_schema: songyan_pinyin}}
keyboard_rewrite:
  adapter_schema: {name}
  source_schema: songyan_pinyin
  lock_map: {{da: "90056", fa: "90084"}}
engine:
  processors: [speller, selector, express_editor]
  segmentors: [abc_segmentor]
  translators: [script_translator, table_translator@songyan_en, "lua_translator@*songyan_csw"]
speller:
  alphabet: "0123456789{alphabet}"
  delimiter: " '"
  algebra:
    - derive/^da$/90056/
    - derive/^fa$/90084/
    - derive/^yi$/y/
{rules}
translator: {{dictionary: songyan_pinyin, prism: {name}, initial_quality: 1.2}}
songyan_en: {{dictionary: songyan_en, prism: {name}_songyan_en, enable_user_dict: false, enable_sentence: false}}
""", encoding="utf-8")
    return name


def worker_mixed_csw_suite(payload: dict) -> dict:
    """Comprehensive one-breath CSW suite (16 realistic dev/daily sentences, 2-letter tech
    acronyms PR/UI/UX/OK, syntactic pre-English preference + top-K emission for LM reranking,
    strict pure-Mandarin anti-collision guards, and Double Pinyin 2-letter safety)."""
    base = Path(payload["work_dir"])

    lex = _build_fixture_lexicon()
    lex["entries"].extend([
        ["我", "wo", 150000, "char"], ["们", "men", 90000, "char"], ["用", "yong", 80000, "char"],
        ["写", "xie", 60000, "char"], ["个", "ge", 120000, "char"], ["打", "da", 70000, "char"],
        ["开", "kai", 70000, "char"], ["看", "kan", 80000, "char"], ["保", "bao", 50000, "char"],
        ["存", "cun", 50000, "char"], ["文", "wen", 60000, "char"], ["件", "jian", 60000, "char"],
        ["前", "qian", 70000, "char"], ["端", "duan", 40000, "char"], ["部", "bu", 80000, "char"],
        ["署", "shu", 30000, "char"], ["服", "fu", 60000, "char"], ["务", "wu", 60000, "char"],
        ["今", "jin", 70000, "char"], ["天", "tian", 90000, "char"], ["吧", "ba", 160000, "char"],
        ["把", "ba", 90000, "char"], ["爸", "ba", 20000, "char"], ["代", "dai", 60000, "char"],
        ["码", "ma", 50000, "char"], ["到", "dao", 120000, "char"], ["了", "le", 300000, "char"],
        ["了", "liao", 62015, "char"], ["料", "liao", 18000, "char"], ["聊", "liao", 15000, "char"],
        ["这", "zhe", 120000, "char"], ["怎", "zen", 60000, "char"], ["么", "me", 60000, "char"],
        ["帮", "bang", 60000, "char"], ["一", "yi", 150000, "char"], ["下", "xia", 90000, "char"],
        ["合", "he", 60000, "char"], ["并", "bing", 60000, "char"], ["改", "gai", 50000, "char"],
        ["该", "gai", 70000, "char"], ["修", "xiu", 40000, "char"], ["局", "ju", 40000, "char"],
        ["提", "ti", 50000, "char"], ["题", "ti", 60000, "char"], ["交", "jiao", 50000, "char"],
        ["可", "ke", 90000, "char"], ["以", "yi", 90000, "char"], ["设", "she", 50000, "char"],
        ["置", "zhi", 50000, "char"], ["央", "yang", 40000, "char"], ["视", "shi", 40000, "char"],
        ["样", "yang", 70000, "char"], ["式", "shi", 50000, "char"], ["河", "he", 50000, "char"],
        ["北", "bei", 60000, "char"], ["喝", "he", 40000, "char"], ["杯", "bei", 35000, "char"],
        ["好", "hao", 120000, "char"], ["色", "se", 40000, "char"], ["丢", "diu", 30000, "char"],
        ["百", "bai", 50000, "char"], ["度", "du", 50000, "char"], ["水", "shui", 60000, "char"],
        ["谁", "shei", 50000, "char"], ["是", "shi", 200000, "char"], ["的", "de", 300000, "char"],
        ["地", "di", 100000, "char"], ["拉", "la", 40000, "char"], ["啦", "la", 70000, "char"],
        ["吗", "ma", 100000, "char"], ["那", "na", 120000, "char"], ["你", "ni", 200000, "char"],
        ["他", "ta", 150000, "char"], ["呀", "ya", 50000, "char"], ["也", "ye", 120000, "char"],
        ["于", "yu", 70000, "char"], ["字", "zi", 60000, "char"], ["次", "ci", 60000, "char"],
        ["四", "si", 60000, "char"], ["爱", "ai", 80000, "char"], ["安", "an", 60000, "char"],
        ["和", "he", 150000, "char"], ["成", "cheng", 80000, "char"], ["功", "gong", 60000, "char"],
        ["会", "hui", 100000, "char"], ["议", "yi", 50000, "char"], ["追", "zhui", 40000, "char"],
        ["求", "qiu", 50000, "char"],
        ["打开", "da kai", 80000, "word"], ["保存", "bao cun", 60000, "word"],
        ["文件", "wen jian", 70000, "word"], ["我们", "wo men", 120000, "word"],
        ["前端", "qian duan", 40000, "word"], ["部署", "bu shu", 40000, "word"],
        ["服务", "fu wu", 60000, "word"], ["今天", "jin tian", 100000, "word"],
        ["开个", "kai ge", 30000, "word"], ["写个", "xie ge", 30000, "word"],
        ["我爸", "wo ba", 50000, "word"], ["我把", "wo ba", 40000, "word"],
        ["代码", "dai ma", 60000, "word"], ["这个", "zhe ge", 100000, "word"],
        ["怎么", "zen me", 90000, "word"], ["帮我", "bang wo", 60000, "word"],
        ["一下", "yi xia", 90000, "word"], ["合并", "he bing", 50000, "word"],
        ["改一下", "gai yi xia", 40000, "word"], ["修改", "xiu gai", 60000, "word"],
        ["布局", "bu ju", 40000, "word"], ["提交", "ti jiao", 50000, "word"],
        ["一个", "yi ge", 120000, "word"], ["可以", "ke yi", 120000, "word"],
        ["看一下", "kan yi xia", 60000, "word"], ["设置", "she zhi", 60000, "word"],
        ["央视", "yang shi", 50000, "word"], ["样式", "yang shi", 35000, "word"],
        ["河北", "he bei", 60000, "word"], ["喝杯", "he bei", 25000, "word"],
        ["好看", "hao kan", 60000, "word"], ["好色", "hao se", 20000, "word"],
        ["丢下", "diu xia", 25000, "word"], ["百度", "bai du", 60000, "word"],
        ["成功", "cheng gong", 80000, "word"], ["会议", "hui yi", 60000, "word"],
        ["追求", "zhui qiu", 50000, "word"],
    ])
    pkg = base / "pkg_mixed_csw"
    lex["entries"].extend([
        ["问", "wen", 70000, "char"], ["候", "hou", 2000, "char"],
        ["的问候", "de wen hou", 30000, "word"],
        ["得", "de", 150000, "char"], ["地", "de", 130000, "char"], ["德", "de", 25000, "char"],
        ["权", "quan", 10000, "char"], ["益", "yi", 12000, "char"],
        ["权益", "quan yi", 40000, "word"],
    ])
    compiler.write_rime_files(lex, pkg, schema_dir=SCHEMA_DIR)
    compact = _compact_csw_fixture(pkg)

    all_schemas = (
        "patch:\n"
        "  schema_list:\n"
        "    - schema: songyan_pinyin\n"
        "    - schema: songyan_flypy\n"
        f"    - schema: {compact}\n"
    )
    s, u, l = _prep_dirs(base, pkg, "mixed_csw", custom_files={"default.custom.yaml": all_schemas})
    r = RealRime(s, u, l)
    r.deploy()

    # The stock Rime used for this fixture lacks the Songyan filter. A legacy
    # session must retain its Chinese choices until the client advertises support.
    sid = r.create_session(compact)
    assert "打开iCloud" not in r.candidates_for_keys(sid, "dajauucloud")[0]
    r.destroy_session(sid)
    sid = r.create_session(compact)
    r.set_property(sid, "_songyan_compact_csw", "1")
    for raw in ("dajauucloud", "90056'jauucloud", "90056jauucloud"):
        choices, _, preedit = r.candidates_for_keys(sid, raw, use_set_input=True)
        assert choices and choices[0] == "打开iCloud", (raw, choices)
        assert preedit == "da kai icloud", (raw, preedit)
    assert "打开iCloud" not in r.candidates_for_keys(sid, "90084'jauucloud", use_set_input=True)[0]
    choices, _, _ = r.candidates_for_keys(sid, "deqebgou")
    assert choices[0] == "的问候" and "的WebGPU" not in choices, choices
    # Missing the final vowel of "de quan yi" also spells "de quant".
    # With two preceding typo repairs on the keyboard, slot three is the last
    # available position for the intended phrase in the first five candidates.
    choices, _, _ = r.candidates_for_keys(sid, "dequabt")
    assert "的权益" in choices[:3] and "的quant" in choices[:3], choices
    r.destroy_session(sid)

    sid = r.create_session("songyan_pinyin")
    # 1. 16 realistic one-breath CSW sentences (case-insensitive exact Top-1)
    csw_16 = [
        ("yongpythonxiegeapi", "用Python写个API"),
        ("dakaivscodekanlog", "打开VSCode看log"),
        ("baocunjsonwenjian", "保存JSON文件"),
        ("womenyongreactxieqianduan", "我们用react写前端"),
        ("yongdockerbushufuwu", "用Docker部署服务"),
        ("jintiankaigemeeting", "今天开个meeting"),
        ("wobajavadaimapushdaogithub", "我把Java代码push到GitHub"),
        ("kaigemeetingliaoapi", "开个meeting聊API"),
        ("zhegebugzenmefix", "这个bug怎么fix"),
        ("bangworeviewyixiapr", "帮我review一下PR"),
        ("baprhebingdaomain", "把PR合并到main"),
        ("mergezhegepr", "merge这个PR"),
        ("gaiyixiaui", "改一下UI"),
        ("xiugaiuibuju", "修改UI布局"),
        ("tijiaoyigepr", "提交一个PR"),
        ("zhegeprkeyimergele", "这个PR可以merge了"),
        ("wobabugfixle", "我把bug fix了"),
        ("kanyixiazhegeui", "看一下这个UI"),
    ]
    for seq, expected in csw_16:
        cands, _, _ = r.candidates_for_keys(sid, seq)
        assert cands and cands[0].lower() == expected.lower(), (
            f"CSW '{seq}': expected {expected!r} #1, got {cands[:5]}"
        )

    # 2. Top-K multi-candidate emission for LM reranking (same-span alternatives present)
    c_wb, _, _ = r.candidates_for_keys(sid, "wobajavadaimapushdaogithub")
    assert "我把Java代码push到GitHub" == c_wb[0] and "我爸Java代码push到GitHub" in c_wb[:4], (
        f"Expected both 我把/我爸 CSW alternatives in top-4: {c_wb[:5]}"
    )
    c_css, _, _ = r.candidates_for_keys(sid, "shezhicssyangshi")
    assert "设置CSS样式" in c_css[:4] and "设置CSS央视" in c_css[:4], (
        f"Expected both 样式/央视 CSW alternatives in top-4 for LM rerank: {c_css[:5]}"
    )
    c_latte, _, _ = r.candidates_for_keys(sid, "hebeilatte")
    assert "喝杯latte" in c_latte[:4] and "河北latte" in c_latte[:4], (
        f"Expected both 喝杯/河北 CSW alternatives in top-4 for LM rerank: {c_latte[:5]}"
    )

    # 3. Pure-Mandarin anti-collision & mid-typing 2-letter flash guards (ZERO ASCII hijack)
    anti_collision = [
        "he", "me", "an", "ai", "de", "di", "ge", "la", "ma", "na", "ni", "ta", "wo",
        "ya", "ye", "yu", "zi", "ci", "si",
        "haok", "haokan", "haos", "haose", "diux", "diuxia", "baid", "baidu",
        "chenggong", "huiyi", "shui", "zhuiqiu",
    ]
    for seq in anti_collision:
        c_zh, _, _ = r.candidates_for_keys(sid, seq)
        assert c_zh and not any(ch.isascii() and ch.isalpha() for ch in c_zh[0]), (
            f"Pure-Mandarin anti-collision failed on '{seq}': got {c_zh[:5]}"
        )
    r.destroy_session(sid)

    # 4. Double Pinyin 2-letter safety (`ui` = `shi` in Flypy must never be hijacked by UI)
    sid_fly = r.create_session("songyan_flypy")
    c_fly_shi, _, _ = r.candidates_for_keys(sid_fly, "woui")
    assert c_fly_shi and not any(ch.isascii() and ch.isalpha() for ch in c_fly_shi[0]), (
        f"Flypy 'woui' (我是) hijacked by 2-letter UI: {c_fly_shi[:5]}"
    )
    r.destroy_session(sid_fly)
    r.finalize()

    return {"csw_suite_verified": len(csw_16), "anti_collision_verified": len(anti_collision)}


def worker_csw_lua_perf_and_cache(payload: dict) -> dict:
    """Verify `songyan_csw_words.lua` `get_prefix3` parity with `build_csw_en_dict.py`,
    and (when a standalone Lua interpreter is available) verify lazy in-place prefix bucket
    parsing, duplicate compact mapped-code preservation, the `pure_zh_exact=false &
    pure_zh_trailing=true` priority-only edge case, and keystroke latency / GC budgets."""
    base = Path(payload["work_dir"])
    gen_out = base / "verify_csw_words.lua"
    subprocess.run(
        [sys.executable, str(ROOT / "builder/build_csw_en_dict.py"), "--out", str(gen_out)],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    gen_src = gen_out.read_text(encoding="utf-8")
    cur_src = (SCHEMA_DIR / "lua/songyan_csw_words.lua").read_text(encoding="utf-8")

    def _extract_get_prefix3(src: str) -> str:
        s = src.index("local prefix3\n")
        e = src.index("\nlocal function parse_set", s)
        return src[s:e]

    assert _extract_get_prefix3(gen_src) == _extract_get_prefix3(cur_src), (
        "songyan_csw_words.lua get_prefix3() does not match builder/build_csw_en_dict.py"
    )
    assert "table.concat" in _extract_get_prefix3(cur_src), (
        "get_prefix3() must use table.concat instead of quadratic string concatenation"
    )

    lua_bin = shutil.which("lua5.4") or shutil.which("lua") or shutil.which("luajit")
    if not lua_bin:
        return {"get_prefix3_parity": True, "lua_bench_skipped": True}

    lua_script = base / "bench_csw_regression.lua"
    lua_script.write_text(r'''
local lua_dir = arg[1]
package.path = lua_dir .. "/?.lua;" .. package.path

function Set(list)
  local s = {}
  for _, v in ipairs(list) do s[v] = true end
  return s
end
function Segment(s, e)
  return { start = s, _end = e, tags = {}, has_tag = function(self, t) return self.tags[t] == true end }
end
function Candidate(typ, s, e, text, comment)
  return { type = typ, start = s, _end = e, text = text, comment = comment, preedit = "", quality = 0 }
end
local yields = {}
function yield(cand) yields[#yields + 1] = cand end

local function make_map(tbl)
  local m = {}
  for k, v in pairs(tbl or {}) do m[k] = v end
  return {
    keys = function()
      local ks = {}
      for k in pairs(m) do ks[#ks + 1] = k end
      table.sort(ks)
      return ks
    end,
    get = function(_, k) return m[k] end,
    get_value = function(_, k) return m[k] and { get_string = function() return tostring(m[k]) end } or nil end,
    set = function(_, k, v) m[k] = v end,
  }
end
function ConfigMap() return make_map({}) end

local mock_tr = {
  dict = { decode = function(_, code) return { code } end },
  query = function(_, input)
    local len = #input
    return {
      iter = function()
        local done = false
        return function()
          if done then return nil end
          done = true
          return {
            _end = len, text = "汉", preedit = input, type = "sentence",
            get_genuine = function() return { to_phrase = function() return { code = input } end } end,
          }
        end
      end,
    }
  end,
}
local mock_en_tr = { query = function() return { iter = function() return function() return nil end end } end }
Component = {
  ScriptTranslator = function() return mock_tr end,
  TableTranslator = function() return mock_en_tr end,
}

local words = require("songyan_csw_words")
local p3 = words.get_prefix3()
assert(type(p3["git"]) == "string", "PREFIX3 bucket should start as a flat string before first lookup")

local csw = require("songyan_csw")
local function make_env(schema_id, compact_opts)
  local strs = { ["songyan_en/tag"] = "abc" }
  local lists, maps, props = {}, { translator = make_map({ dictionary = "songyan_pinyin" }) }, {}
  if compact_opts then
    strs["keyboard_adapter/source_schema"] = compact_opts.source
    strs["keyboard_adapter/adapter_schema"] = schema_id
    strs["keyboard_rewrite/adapter_schema"] = schema_id
    strs["keyboard_rewrite/source_schema"] = compact_opts.source
    strs["translator/dictionary"] = "songyan_pinyin"
    strs["songyan_en/prism"] = schema_id .. "_songyan_en"
    props["_songyan_compact_csw"] = "1"
    lists["speller/algebra"] = {
      size = #compact_opts.rules,
      get_value_at = function(_, idx)
        local r = compact_opts.rules[idx + 1]
        return r and { get_string = function() return r end } or nil
      end,
    }
  end
  local cfg = {
    get_string = function(_, k) return strs[k] end,
    get_list = function(_, k) return lists[k] end,
    get_map = function(_, k) return maps[k] end,
    set_map = function(_, k, v) maps[k] = v end,
    set_bool = function() end,
  }
  return {
    engine = {
      schema = { schema_id = schema_id, config = cfg },
      context = { get_property = function(_, k) return props[k] or "" end },
    },
  }
end

local env = make_env("songyan_pinyin")
csw.init(env)
local function run_one(inp, target_env)
  yields = {}
  local seg = Segment(0, #inp)
  seg.tags = Set({ "abc" })
  csw.func(inp, seg, target_env or env)
  return yields
end

-- 1. Lazy in-place parsing of PREFIX3 bucket into flat strided array (stride 5)
local out_gh = run_one("woyonggithub")
assert(#out_gh >= 1, "Expected CSW candidate for woyonggithub")
assert(type(p3["git"]) == "table" and (#p3["git"] % 5) == 0 and #p3["git"] >= 5,
  "Accessed PREFIX3 bucket must be lazily cached in place as a flat stride-5 array")

-- 2. Edge case: pure_zh_exact=false & pure_zh_trailing=true excludes non-is_prio spans
-- `womakek` (`wo ma ke` + trailing `k`) has non-prio `make`; must emit zero candidates.
assert(#run_one("womakek") == 0, "Non-prio span leaked into trailing-initial fallback on womakek")
-- `woyonggithubk` (`wo yong` + prio `github` + trailing `k`) must still emit.
assert(#run_one("woyonggithubk") >= 1, "Priority span missing in trailing-initial fallback on woyonggithubk")

-- 3. Compact 14-key lookup and 9-key duplicate mapped code preservation
local alphabet, folded, rules_14 = "abcdefghijklmnopqrstuvwxyz", "abcdedggujjlmbooqeatucqztz", {}
for i = 1, #alphabet do
  local a, b = string.sub(alphabet, i, i), string.sub(folded, i, i)
  if a ~= b then rules_14[#rules_14 + 1] = "derive/" .. a .. "/" .. b .. "/" end
end
local env_c = make_env("keyboard_0123456789abcdef0123_14", { source = "songyan_pinyin", rules = rules_14 })
csw.init(env_c)
assert(#run_one("dajauucloud", env_c) >= 1, "Compact 14-key CSW failed on dajauucloud")

local rules_9 = {
  "derive/[abc]/2/", "derive/[def]/3/", "derive/[ghi]/4/", "derive/[jkl]/5/",
  "derive/[mno]/6/", "derive/[pqrs]/7/", "derive/[tuv]/8/", "derive/[wxyz]/9/",
}
local env_9 = make_env("keyboard_0123456789abcdef0123_9", { source = "songyan_flypy", rules = rules_9 })
csw.init(env_9)
-- Trigger lazy parse of bucket "468" (contains duplicate mapped code "46835" for Intel & hotel)
run_one("9646835", env_9)
local arr_468 = env_9.compact.index["468"]
assert(type(arr_468) == "table" and (#arr_468 % 5) == 0, "9-key compact bucket not lazily parsed")
local dup_cnt = 0
for idx = 1, #arr_468, 5 do
  if arr_468[idx] == "46835" then dup_cnt = dup_cnt + 1 end
end
assert(dup_cnt >= 2, "Duplicate folded code '46835' lost in 9-key compact.index strided array")

-- 4. Microbenchmark: pure Chinese, mid-word, and mixed inputs
local suites = {
  pure_zh = { "zhonghuarenmingongheguo", "woxiangqujiting", "jintiantianqizhenhao", "womenyiqiquchifanba" },
  mid_word = { "woyonggithubk", "woyonggithubkand", "woxiangquj", "haok", "diux", "baid" },
  mixed = { "woyonggithubkandocker", "zhegebugzenmexiu", "wobajavadaimapushdaogithub", "gaiyixiaui" },
}
local stats = {}
for name, inputs in pairs(suites) do
  for _, inp in ipairs(inputs) do run_one(inp) end
  collectgarbage("collect")
  collectgarbage("stop")
  local m0 = collectgarbage("count")
  local t0 = os.clock()
  local calls = 0
  for _ = 1, 200 do
    for _, inp in ipairs(inputs) do
      run_one(inp)
      calls = calls + 1
    end
  end
  local t1 = os.clock()
  local m1 = collectgarbage("count")
  collectgarbage("restart")
  local us = ((t1 - t0) * 1e6) / calls
  local b = ((m1 - m0) * 1024) / calls
  stats[name] = string.format("%.2fus/%.0fB", us, b)
  if name == "pure_zh" then
    assert(b < 2048, string.format("pure_zh GC alloc regression: %.1f B/call", b))
  end
end
print("LUA_BENCH_OK pure_zh=" .. stats.pure_zh .. " mid_word=" .. stats.mid_word .. " mixed=" .. stats.mixed)
''', encoding="utf-8")

    proc = subprocess.run(
        [lua_bin, str(lua_script), str(SCHEMA_DIR / "lua")],
        check=True,
        capture_output=True,
        text=True,
    )
    out_line = proc.stdout.strip().splitlines()[-1]
    assert out_line.startswith("LUA_BENCH_OK "), f"Unexpected Lua benchmark output: {proc.stdout!r}"
    return {"get_prefix3_parity": True, "lua_bench": out_line}


def worker_verify_unzipped_release(payload: dict) -> dict:
    """Verify packaged input methods, -8.0/-5.0/mh=8 config, and basic decode via RealRime."""
    base = Path(payload["work_dir"])
    pkg = Path(payload["pkg_dir"])
    s_def, u_def, l_def = _prep_dirs(
        base,
        pkg,
        "release_e2e_def",
        custom_files={
            "songyan_pinyin.custom.yaml": (
                "patch:\n"
                "  translator/enable_correction: true\n"
                "  translator/max_sentences: 5\n"
            ),
        },
    )
    r = RealRime(s_def, u_def, l_def)
    r.deploy()
    sid = r.create_session("songyan_pinyin")
    c_nh, _, _ = r.candidates_for_keys(sid, "nihao")
    c_zg, _, _ = r.candidates_for_keys(sid, "zhongguo")
    c_sd, _, _ = r.candidates_for_keys(sid, "shide")
    if len(list((pkg / "dicts/songyan_base.dict.yaml").read_text(encoding="utf-8").splitlines())) > 10_000:
        from test_key_index import lookup

        # A spelling can be assembled by librime even when the keyboard's
        # typo search no longer has the complete word in its compact index.
        index = (pkg / "dicts/songyan_spelling.syki").read_bytes()
        for spelling, word in (
            ("ji ting", "机厅"), ("li ting", "力挺"), ("hang jia", "行家"),
            ("ruan jian pan", "软键盘"), ("an jian yin", "按键音"),
            ("hou xuan kuang", "候选框"), ("yu yin shu ru fa", "语音输入法"),
            ("huan hang fu", "换行符"), ("sao ma qu jian", "扫码取件"),
            ("cha yi", "差异"), ("lia ren", "俩人"), ("ji shu", "奇数"),
            ("cen ci bu qi", "参差不齐"), ("si ji", "伺机"),
            ("zhong pao", "重炮"), ("chong pao", "重炮"), ("zhong pao shou", "重炮手"),
        ):
            assert word in lookup(index, spelling), f"Missing spelling {spelling} for {word}"
        assert c_sd and c_sd[0] == "是的", f"Unzipped release 'shide' expected '是的' #1, got {c_sd[:5]}"
        for keys, expected in (
            ("neihuier", "那会儿"), ("zheibian", "这边"),
            ("qucanma", "取餐码"), ("jiujianpinyin", "九键拼音"),
            ("jiujianshurufa", "九键输入法"), ("houxuanzi", "候选字"),
            ("zhongyinghunshu", "中英混输"), ("gemini", "Gemini"),
            ("woxiangqujiting", "我想去机厅"), ("liting", "力挺"),
            ("jiting", "急停"), ("living", "living"), ("dadi", "大地"),
            ("hangjia", "行家"), ("hangqing", "行情"), ("xingqing", "性情"),
            ("zhongfa", "重罚"), ("chongfa", "重发"), ("chonglian", "重连"),
            ("zhongwu", "中午"), ("zhongkouwei", "重口味"), ("yuemi", "乐迷"),
            ("zhangzheyang", "长这样"), ("changan", "长安"),
            ("changanshuohua", "长按说话"), ("huanhangjian", "换行键"),
            ("houxuanxiang", "候选项"), ("saoyisao", "扫一扫"),
            ("zidonghuanhang", "自动换行"), ("xingju", "刑拘"),
            ("saomaqujian", "扫码取件"), ("zhuoyouguan", "桌游馆"),
            ("chayi", "差异"), ("zaban", "咋办"), ("cencibuqi", "参差不齐"),
            ("jiou", "奇偶"), ("zhongquanchuji", "重拳出击"), ("tumo", "涂抹"),
            ("siji", "司机"), ("jishu", "技术"), ("zhixingqingkuang", "执行情况"),
            ("zhongpao", "重炮"), ("chongpao", "冲泡"),
            ("zhongpaoshou", "重炮手"), ("quguangcenci", "屈光参差"),
        ):
            candidates, _, _ = r.candidates_for_keys(sid, keys)
            assert candidates and candidates[0] == expected, f"{keys} expected {expected}, got {candidates[:5]}"
        for keys, expected in (
            ("ji'ting", "机厅"), ("jiujian", "九键"), ("dadi", "打的"),
            ("chayi", "诧异"), ("ciyi", "词义"), ("chongpao", "重炮"),
        ):
            candidates, _, _ = r.candidates_for_keys(sid, keys)
            assert expected in candidates[:5], f"{keys} missing {expected} in {candidates[:5]}"
    # Mixed-input regression with enable_correction: true (Songyan Android/iOS default)
    for en_seq, en_exp in [
        ("android", "Android"),
        ("google", "Google"),
        ("iphone", "iPhone"),
        ("github", "GitHub"),
        ("python", "Python"),
        ("hello", "hello"),
    ]:
        c_en, _, _ = r.candidates_for_keys(sid, en_seq)
        assert c_en and c_en[0] == en_exp, (
            f"Unzipped release mixed English ({en_seq} with correction=true) failed: {c_en[:5]}"
        )
    r.destroy_session(sid)
    sid_en = r.create_session("songyan_en")
    c_th, _, _ = r.candidates_for_keys(sid_en, "th")
    c_andr, _, _ = r.candidates_for_keys(sid_en, "andr")
    assert "the" in c_th[:3] and "this" in c_th[:3] and "that" in c_th[:3], f"ABC 'th' failed: {c_th[:5]}"
    assert c_andr and c_andr[0] == "Android", f"ABC 'andr' failed: {c_andr[:5]}"
    r.destroy_session(sid_en)
    sid_fly = r.create_session("songyan_flypy")
    c_fly, _, _ = r.candidates_for_keys(sid_fly, "nihc")
    r.destroy_session(sid_fly)
    sid_yue = r.create_session("songyan_jyutping")
    c_yue, _, _ = r.candidates_for_keys(sid_yue, "jamcaa")
    r.destroy_session(sid_yue)
    r.finalize()
    assert c_yue and c_yue[0] == "飲茶", f"Unzipped release Jyutping jamcaa failed: {c_yue[:5]}"
    assert c_nh and c_nh[0] == "你好", f"Unzipped release nihao failed: {c_nh[:5]}"
    assert c_zg and c_zg[0] == "中国", f"Unzipped release zhongguo failed: {c_zg[:5]}"
    assert c_fly and c_fly[0] == "你好", f"Unzipped release flypy nihc failed: {c_fly[:5]}"

    build_def = u_def / "build"
    for schema_id in INPUT_METHODS:
        assert (build_def / f"{schema_id}.prism.bin").is_file(), f"Missing {schema_id}.prism.bin"
    compiled_txt = (build_def / "songyan_pinyin.schema.yaml").read_text(encoding="utf-8")
    assert re.search(r'edge_penalty:\s*"?-8\.0"?', compiled_txt), "Compiled schema missing edge_penalty: -8.0"
    assert re.search(r'no_model_edge_penalty:\s*"?-5\.0"?', compiled_txt), "Compiled schema missing no_model_edge_penalty: -5.0"
    assert re.search(r'max_homophones:\s*8\b', compiled_txt), "Compiled schema missing max_homophones: 8"
    return {
        "default_schemas": len(INPUT_METHODS),
        "penalties_verified": {"edge_penalty": -8.0, "no_model_edge_penalty": -5.0, "max_homophones": 8},
    }


def verify_existing_release_zip(zip_path: Path, work_dir: Path) -> dict:
    """Validate an existing release ZIP archive end-to-end with RealRime."""
    unzipped = work_dir / f"verify_{zip_path.stem}"
    unzipped.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as zf:
        assert zf.testzip() is None, f"Corrupt zip entry detected in {zip_path}"
        names = set(zf.namelist())
        for req in ("LICENSE", "NOTICE", "manifest.yaml", "default.yaml", "songyan_app_settings.yaml"):
            assert req in names, f"Release zip {zip_path.name} missing {req}"
        zf.extractall(unzipped)
    hygiene = check_package_hygiene(unzipped)
    deploy_res = _run_case_in_subproc(
        "verify_unzipped",
        {"work_dir": str(work_dir / f"verify_run_{zip_path.stem}"), "pkg_dir": str(unzipped)},
    )
    return {
        "zip": zip_path.name,
        "zip_bytes": zip_path.stat().st_size,
        "hygiene": hygiene,
        **deploy_res,
    }


def worker_disable_extend_dict(payload: dict) -> dict:
    """Verify commenting out `- dicts/songyan_extend` in songyan_pinyin.dict.yaml deploys cleanly
    with only dicts/songyan_base active."""
    base = Path(payload["work_dir"])
    pkg = Path(payload["pkg_dir"])
    s_dir, u_dir, l_dir = _prep_dirs(base, pkg, "disable_extend")
    master_path = s_dir / "songyan_pinyin.dict.yaml"
    master_txt = master_path.read_text(encoding="utf-8")
    patched = re.sub(r"(?m)^(\s*-\s*dicts/songyan_extend\s*)$", r"  # - dicts/songyan_extend", master_txt)
    assert patched != master_txt, "Failed to comment out dicts/songyan_extend"
    master_path.write_text(patched, encoding="utf-8")

    r = RealRime(s_dir, u_dir, l_dir)
    r.deploy()
    sid = r.create_session("songyan_pinyin")
    c_nh, _, _ = r.candidates_for_keys(sid, "nihao")
    c_ext, _, _ = r.candidates_for_keys(sid, "zhonghuarenmingongheguo")
    r.destroy_session(sid)
    r.finalize()
    assert c_nh and c_nh[0] == "你好", f"Base dict decode failed with extend disabled: {c_nh[:3]}"
    # Without the extend-only phrase entry, the 7-char phrase is not emitted as a single top-1 phrase
    assert not (c_ext and c_ext[0] == "中华人民共和国"), f"Extend entry unexpectedly remained active: {c_ext[:3]}"
    return {"base_ok": c_nh[0], "extend_disabled": True}


def run_release_zip_e2e_test(
    lex: dict,
    base_lex: dict,
    work_dir: Path,
) -> dict:
    """Build release ZIP in .scratch, unzip cleanly, deploy on real librime,
    verify default deployment, -8.0/-5.0 settings, and existing + 1-commit OOV UserDict learning."""
    zip_path = work_dir / "release_e2e" / "songyan-pinyin.zip"
    meta = packager.build_release_zip(
        lex=lex,
        base_lex=base_lex,
        zip_path=zip_path,
        alpha=1.35,
        w_max=10_000_000.0,
        edge_penalty=-8.0,
        no_model_edge_penalty=-5.0,
        schema_dir=SCHEMA_DIR,
        stage_parent=work_dir / "release_e2e_stage",
    )
    assert zip_path.is_file(), f"Release zip not created: {zip_path}"
    assert hashlib.sha256(zip_path.read_bytes()).hexdigest() == meta["sha256"]

    unzipped = work_dir / "release_e2e_unzipped"
    unzipped.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as zf:
        assert zf.testzip() is None, "Corrupt zip entry detected"
        names = set(zf.namelist())
        for req in ("LICENSE", "NOTICE", "manifest.yaml", "default.yaml", "songyan_app_settings.yaml"):
            assert req in names, f"Release zip missing {req}"
        zf.extractall(unzipped)

    deployed = _run_case_in_subproc(
        "verify_unzipped",
        {"work_dir": str(work_dir / "release_e2e_def_rime"), "pkg_dir": str(unzipped)},
    )

    out: dict = {
        "zip_bytes": meta["zip_bytes"],
        "sha256": meta["sha256"][:16],
        "default_schemas": deployed["default_schemas"],
        "penalties_verified": {"edge_penalty": -8.0, "no_model_edge_penalty": -5.0, "max_homophones": 8},
    }

    # 2. Verify UserDictionary (existing + OOV 1-commit + cross-schema sharing) on unzipped release package
    out["userdict"] = _run_case_in_subproc(
        "userdict",
        {"work_dir": str(work_dir / "release_e2e_ud"), "pkg_dir": str(unzipped)},
    )

    return out


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--fast", action="store_true", help="Run compact fixture real-librime test suite")
    p.add_argument("--verify-zip", type=Path, action="append", default=None, help="Verify one or more built release ZIPs with real librime")
    p.add_argument("--_worker", type=str, default=None, help=argparse.SUPPRESS)
    args = p.parse_args()

    if args._worker:
        payload = json.loads(sys.stdin.read())
        workers = {
            "default_methods": worker_default_input_methods,
            "all4": worker_all_4_input_methods,
            "fuzzy_off": worker_fuzzy_pinyin,
            "fuzzy_on": worker_fuzzy_pinyin_on,
            "fuzzy_ian": worker_fuzzy_ian_iang,
            "opencc_emoji": worker_opencc_and_emoji,
            "punct_en_lua": worker_punct_symbols_en_lua,
            "coexist": worker_coexistence_and_toggles,
            "userdict": worker_userdict_learning,
            "verify_unzipped": worker_verify_unzipped_release,
            "disable_extend": worker_disable_extend_dict,
            "cantonese_toggle": worker_cantonese_toggle,
            "allowed_packs": worker_allowed_packs_contract,
            "modern_en": worker_modern_en_lexicon,
            "native_jyutping": worker_native_jyutping,
            "one_breath_csw": worker_one_breath_csw,
            "csw_r2_adversarial": worker_csw_adversarial_regressions,
            "neibianju_heteronym": worker_neibianju_heteronym_regression,
            "mixed_csw_suite": worker_mixed_csw_suite,
            "csw_lua_perf_and_cache": worker_csw_lua_perf_and_cache,
        }
        res = workers[args._worker](payload)
        print("__RESULT__" + json.dumps(res, ensure_ascii=False))
        return

    _find_librime()
    work_dir = SCRATCH / "test_schema_librime"
    _trash(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    if args.verify_zip:
        for zp in args.verify_zip:
            t0 = time.time()
            res = verify_existing_release_zip(zp, work_dir)
            print(
                f"  [PASS] Verified release ZIP {res['zip']} ({res['zip_bytes']/1e6:.2f} MB): "
                f"default input methods + -8.0/-5.0/mh=8 + decode ({time.time()-t0:.2f}s)",
                flush=True,
            )
        _trash(work_dir)
        print(f"\nALL RELEASE ZIPS VERIFIED: {len(args.verify_zip)}/{len(args.verify_zip)}", flush=True)
        return

    fixture_lex = _build_fixture_lexicon()
    fixture_base_lex = {"entries": [e for e in fixture_lex["entries"] if e[0] != "中华人民共和国"]}
    pkg_dir = work_dir / "pkg_fast"
    print("[setup] Compiling compact two-tier package for feature tests...", flush=True)
    compiler.write_rime_files(fixture_lex, pkg_dir, schema_dir=SCHEMA_DIR, base_lex=fixture_base_lex)
    # Keep the 130-word compact test fixture hermetic even after schema/dicts/songyan_hotwords.dict.yaml
    # is populated with real community hotwords.
    (pkg_dir / "dicts" / "songyan_hotwords.dict.yaml").write_text(
        "---\nname: dicts/songyan_hotwords\nversion: \"fixture\"\nsort: by_weight\nuse_preset_vocabulary: false\n...\n",
        encoding="utf-8",
    )
    (pkg_dir / "dicts" / "songyan_en_hotwords.dict.yaml").write_text(
        "---\nname: dicts/songyan_en_hotwords\nversion: \"fixture\"\nsort: by_weight\nuse_preset_vocabulary: false\n...\n",
        encoding="utf-8",
    )

    suite = [
        ("1. Default input methods", "default_methods"),
        ("2. All 4 Core Input Methods + CompactSchemaAdapter Preconditions", "all4"),
        ("3. Fuzzy Pinyin Default OFF (strict)", "fuzzy_off"),
        ("4. Fuzzy Pinyin ON (10 pairs + no ian leak + Flypy)", "fuzzy_on"),
        ("5. Fuzzy Pinyin ON (11th pair ian/iang bidirectional)", "fuzzy_ian"),
        ("6. OpenCC (s2t / s2tw / s2hk) & Emoji Toggle", "opencc_emoji"),
        ("7. Punctuation, /fh Symbols, English Mixed, Lua Triggers", "punct_en_lua"),
        ("8. App Settings vs User .custom.yaml Coexistence", "coexist"),
        ("9. UserDictionary (Existing + OOV + Cross-Schema Sharing)", "userdict"),
        ("10. Disable Optional dicts/songyan_extend Cleanly", "disable_extend"),
        ("11. Optional Cantonese Lexicon Toggle (Full/Flypy/HK-Trad/Legacy)", "cantonese_toggle"),
        ("12. Input Languages by Schema", "allowed_packs"),
        ("13. Modern 2024-2026 Tech/AI/CSW English Lexicon Refresh", "modern_en"),
        ("14. Native HK Cantonese Jyutping Schema & Dictionary", "native_jyutping"),
        ("15. One-Breath CSW Composition, Collision Safety & Toggle Gate", "one_breath_csw"),
        ("16. neibianju (内边距) & Secondary Heteronym Demotion Regression", "neibianju_heteronym"),
        ("17. Round 2 CSW Adversarial Regressions (Partial/Apos/MSPY/Fuzzy/Stress/Jyutping)", "csw_r2_adversarial"),
        ("18. One-Breath CSW 18-Sentence Suite, Top-K Emission & Anti-Collision", "mixed_csw_suite"),
        ("19. CSW Lazy Prefix Buckets, Edge Cases & Lua Microbenchmark", "csw_lua_perf_and_cache"),
    ]

    passed = 0
    results = {}

    t0 = time.time()
    results["hygiene"] = check_package_hygiene(pkg_dir)
    passed += 1
    print(f"  [PASS] 0. Package Hygiene & Android/iOS Compatibility ({time.time()-t0:.2f}s)", flush=True)

    for title, key in suite:
        t0 = time.time()
        res = _run_case_in_subproc(key, {"work_dir": str(work_dir), "pkg_dir": str(pkg_dir)})
        passed += 1
        results[key] = res
        print(f"  [PASS] {title} ({time.time()-t0:.2f}s)", flush=True)

    t0 = time.time()
    res_zip = run_release_zip_e2e_test(fixture_lex, fixture_base_lex, work_dir)
    passed += 1
    results["release_zip_fast"] = res_zip
    print(
        f"  [PASS] 11. Release ZIP E2E (compact fixture): "
        f"default input methods + -8.0/-5.0 + UserDict ({time.time()-t0:.2f}s)",
        flush=True,
    )

    _trash(work_dir)
    print(f"\nALL TESTS PASSED: {passed}/{passed}", flush=True)


if __name__ == "__main__":
    main()
