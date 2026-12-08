"""
Comprehensive Real-librime Test Suite for `songyan-pinyin` Schema Package (GPL-3.0-only).

Runs against REAL `librime` in completely isolated `.scratch/` workspaces (NEVER touches ~/Library/Rime!):
  - Verifies Lua triggers, OpenCC s2t/s2tw/s2hk/emoji, all 4 core input methods,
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
def worker_default_single_prism(payload: dict) -> dict:
    """Default deploy (without default.custom.yaml) compiles all 4 bundled schemas sharing one dict."""
    base = Path(payload["work_dir"])
    pkg = Path(payload["pkg_dir"])
    s0, u0, l0 = _prep_dirs(base, pkg, "default_all4")
    r0 = RealRime(s0, u0, l0)
    r0.deploy()
    r0.finalize()
    build0 = u0 / "build"
    for sid in ("songyan_pinyin", "songyan_flypy", "songyan_double_pinyin", "songyan_mspy"):
        assert (build0 / f"{sid}.prism.bin").is_file(), f"Default deploy missing {sid}.prism.bin"
    return {"default_schemas": 4}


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
    expected_schemas = [
        "songyan_pinyin",
        "songyan_flypy",
        "songyan_double_pinyin",
        "songyan_mspy",
    ]
    listed_default = re.findall(r"(?m)^\s*-\s*schema:\s*(\S+)\s*$", default_txt)
    assert listed_default == expected_schemas, (
        f"default.yaml schema_list must enable all 4 schemas {expected_schemas}, got {listed_default}"
    )
    for sid in expected_schemas:
        assert f"- {sid}" in manifest_txt, f"manifest.yaml missing entrypoint: {sid}"

    # Ensure removed schemas do not linger in package
    for removed in ("songyan_sogou", "songyan_abc", "songyan_ziguang", "songyan_t9"):
        assert not (pkg_dir / f"{removed}.schema.yaml").exists(), f"Removed schema still exists: {removed}"

    bundled_opencc = {"s2t.json", "s2tw.json", "s2twp.json", "s2hk.json"}
    for sid in expected_schemas + ["songyan_en"]:
        p = pkg_dir / f"{sid}.schema.yaml"
        assert p.is_file(), f"Missing schema file: {p}"
        txt = p.read_text(encoding="utf-8")
        m_id = re.search(r"(?m)^\s*schema_id:\s*(\S+)\s*$", txt)
        assert m_id and m_id.group(1) == sid, f"schema_id mismatch in {p.name}"
        # Never place root-level __patch in *.schema.yaml (would disable AutoPatchConfigPlugin!)
        assert not re.search(r"(?m)^__patch:", txt), f"{p.name} has root-level __patch!"
        if sid != "songyan_en":
            assert re.search(r"(?m)^keyboard_adapter_source:\s*canonical_pinyin\s*$", txt), (
                f"{sid} missing keyboard_adapter_source: canonical_pinyin"
            )
            m_alpha = re.search(r'(?m)^\s*alphabet:\s*"?([^"\n]+)"?\s*$', txt)
            assert m_alpha, f"{sid} missing speller/alphabet"
            alpha = m_alpha.group(1).strip()
            assert set(alpha).issubset(set("abcdefghijklmnopqrstuvwxyz;")), (
                f"{sid} speller/alphabet not CompactSchemaAdapter-safe: {alpha}"
            )

    # Check modular dicts + opencc + lua files exist
    for rel in (
        "songyan_pinyin.dict.yaml",
        "songyan_en.dict.yaml",
        "dicts/songyan_base.dict.yaml",
        "dicts/songyan_extend.dict.yaml",
        "dicts/songyan_en.dict.yaml",
        "songyan_base.yaml",
        "songyan_algebra.yaml",
        "songyan_symbols.yaml",
        "songyan_app_settings.yaml",
        "lua/songyan_date.lua",
        "lua/songyan_en_rank.lua",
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
    for lua_name in ("lua/songyan_date.lua", "lua/songyan_en_rank.lua"):
        lua_src = (pkg_dir / lua_name).read_text(encoding="utf-8")
        for forbidden in ("io.open", "io.popen", "os.execute", "os.remove", "os.rename", "os.getenv", "os.exit", "loadlib", "dofile"):
            assert forbidden not in lua_src, f"Sandbox-forbidden Lua call `{forbidden}` in {lua_name}"

    # Check both base and extend tables enabled by default + commented Cantonese slot + yue master dict
    master_dict = (pkg_dir / "songyan_pinyin.dict.yaml").read_text(encoding="utf-8")
    assert re.search(r"(?m)^\s*-\s*dicts/songyan_base\s*$", master_dict), "Missing default dicts/songyan_base import"
    assert re.search(r"(?m)^\s*-\s*dicts/songyan_extend\s*$", master_dict), "Missing default dicts/songyan_extend import"
    assert "# - dicts/songyan_yue" in master_dict, "Missing commented dicts/songyan_yue Cantonese slot"
    yue_master = (pkg_dir / "songyan_pinyin_yue.dict.yaml").read_text(encoding="utf-8")
    assert re.search(r"(?m)^\s*-\s*dicts/songyan_yue\s*$", yue_master), "Missing dicts/songyan_yue import in songyan_pinyin_yue.dict.yaml"
    assert (pkg_dir / "dicts/songyan_yue.dict.yaml").is_file(), "Missing dicts/songyan_yue.dict.yaml"
    return {"schemas": len(expected_schemas), "sandbox_ok": True}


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


def worker_verify_unzipped_release(payload: dict) -> dict:
    """Verify default 4-schema deploy, -8.0/-5.0/mh=8 config, and basic decode via RealRime."""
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
        assert c_sd and c_sd[0] == "是的", f"Unzipped release 'shide' expected '是的' #1, got {c_sd[:5]}"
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
    r.finalize()
    assert c_nh and c_nh[0] == "你好", f"Unzipped release nihao failed: {c_nh[:5]}"
    assert c_zg and c_zg[0] == "中国", f"Unzipped release zhongguo failed: {c_zg[:5]}"
    assert c_fly and c_fly[0] == "你好", f"Unzipped release flypy nihc failed: {c_fly[:5]}"

    build_def = u_def / "build"
    for schema_id in ("songyan_pinyin", "songyan_flypy", "songyan_double_pinyin", "songyan_mspy"):
        assert (build_def / f"{schema_id}.prism.bin").is_file(), f"Missing {schema_id}.prism.bin"
    compiled_txt = (build_def / "songyan_pinyin.schema.yaml").read_text(encoding="utf-8")
    assert re.search(r'edge_penalty:\s*"?-8\.0"?', compiled_txt), "Compiled schema missing edge_penalty: -8.0"
    assert re.search(r'no_model_edge_penalty:\s*"?-5\.0"?', compiled_txt), "Compiled schema missing no_model_edge_penalty: -5.0"
    assert re.search(r'max_homophones:\s*8\b', compiled_txt), "Compiled schema missing max_homophones: 8"
    return {
        "default_schemas": 4,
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
    verify single-prism default deploy, -8.0/-5.0 settings, and existing + 1-commit OOV UserDict learning."""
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

    # 1. Verify single-prism default deploy on real librime
    _run_case_in_subproc(
        "verify_unzipped",
        {"work_dir": str(work_dir / "release_e2e_def_rime"), "pkg_dir": str(unzipped)},
    )

    out: dict = {
        "zip_bytes": meta["zip_bytes"],
        "sha256": meta["sha256"][:16],
        "single_prism_only": True,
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
            "single_prism": worker_default_single_prism,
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
                f"Option B single-prism + -8.0/-5.0/mh=8 + decode ({time.time()-t0:.2f}s)",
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
        ("1. Default Single-Prism Deploy", "single_prism"),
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
        f"single-prism + -8.0/-5.0 + UserDict ({time.time()-t0:.2f}s)",
        flush=True,
    )

    _trash(work_dir)
    print(f"\nALL TESTS PASSED: {passed}/{passed}", flush=True)


if __name__ == "__main__":
    main()
