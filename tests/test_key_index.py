"""Look up words in the same serialized ranges that the mobile spelling search uses."""
import struct
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "builder"))
from build_key_index import build  # noqa: E402
from compile_rime_dict import write_prebuilt_tables, write_rime_files  # noqa: E402


def lookup(index: bytes, reading: str) -> list[str]:
    _, _, symbols, count, _ = struct.unpack_from("<4sIIII", index)
    labels = [index[20 + i * 8:28 + i * 8].rstrip(b"\0").decode() for i in range(symbols)]
    nodes = 20 + symbols * 8

    def node(i):
        return struct.unpack_from("<IIH", index, nodes + i * 10)

    pos = 0
    for syllable in reading.split():
        children = range(node(pos)[0], node(pos + 1)[0])
        match = next((i for i in children if labels[node(i)[2]] == syllable), None)
        if match is None:
            return []
        pos = match
    start = nodes + (count + 1) * 10
    offset, end = start + node(pos)[1], start + node(pos + 1)[1]
    words = []
    while offset < end:
        _, size = struct.unpack_from("<hB", index, offset)
        offset += 3
        words.append(index[offset:offset + size].decode())
        offset += size
    return words


class KeyIndexTest(unittest.TestCase):
    def test_compounds_keep_their_own_readings_when_repacked(self):
        base = {"entries": [
            ("行情", "xing qing", 500), ("性情", "xing qing", 400),
            ("行李", "xing li", 150), ("重罚", "chong fa", 120),
            ("重发", "chong fa", 100), ("还得", "hai dei", 130),
            ("乐迷", "le mi", 80), ("长这样", "chang zhe yang", 60),
            ("差异", "ci yi", 500), ("词义", "ci yi", 120),
            ("诧异", "cha yi", 80), ("差异很大", "ci yi hen da", 100),
            ("水平参差不齐", "shui ping can ci bu qi", 95),
            ("还得获得", "hai dei huo dei", 70),
            ("执行情况", "zhi xing qing kuang", 200),
            ("生抽调味", "sheng chou tiao wei", 50), ("冷藏区", "leng cang qu", 80),
            ("俩人", "liang ren", 120), ("伎俩", "ji liang", 90),
            ("重炮", "chong pao", 90), ("冲泡", "chong pao", 138),
            ("重炮手", "chong pao shou", 17),
            ("屈光参差", "qu guang can cha", 80), ("参差的", "cen cha de", 60),
            ("调时差", "diao shi chai", 40), ("调时差", "tiao shi cha", 30),
        ]}
        # The same source sometimes includes a valid alternative for a bad
        # reading. Duplicate counts must not let 行情 overtake 航情 here.
        full = {"entries": base["entries"] + [
            ("行情", "hang qing", 800), ("航情", "hang qing", 1000),
        ]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_rime_files(full, root / "fresh", alpha=1.0, base_lex=base)
            write_prebuilt_tables(root / "fresh/dicts", root / "repacked", "test", 1.0)
            for stage in ("fresh", "repacked"):
                d = root / stage / "dicts"
                path = d / "songyan_spelling.syki"
                build(d, path)
                index = path.read_bytes()
                with self.subTest(stage=stage):
                    self.assertEqual(lookup(index, "xing qing"), ["性情"])
                    self.assertEqual(lookup(index, "hang qing"), ["航情", "行情"])
                    self.assertEqual(lookup(index, "xing li"), ["行李"])
                    self.assertEqual(lookup(index, "chong fa"), ["重发"])
                    self.assertEqual(lookup(index, "zhong fa"), ["重罚"])
                    self.assertEqual(lookup(index, "hai dei"), ["还得"])
                    self.assertEqual(lookup(index, "yue mi"), ["乐迷"])
                    self.assertEqual(lookup(index, "zhang zhe yang"), ["长这样"])
                    self.assertEqual(lookup(index, "ci yi"), ["词义"])
                    self.assertEqual(lookup(index, "cha yi"), ["差异", "诧异"])
                    self.assertEqual(lookup(index, "cha yi hen da"), ["差异很大"])
                    self.assertEqual(lookup(index, "shui ping cen ci bu qi"), ["水平参差不齐"])
                    self.assertEqual(lookup(index, "hai dei huo de"), ["还得获得"])
                    self.assertEqual(lookup(index, "zhi xing qing kuang"), ["执行情况"])
                    self.assertEqual(lookup(index, "sheng chou tiao wei"), ["生抽调味"])
                    self.assertEqual(lookup(index, "leng cang qu"), ["冷藏区"])
                    self.assertEqual(lookup(index, "lia ren"), ["俩人"])
                    self.assertEqual(lookup(index, "ji liang"), ["伎俩"])
                    self.assertEqual(lookup(index, "zhong pao"), ["重炮"])
                    self.assertEqual(lookup(index, "chong pao"), ["冲泡", "重炮"])
                    self.assertEqual(lookup(index, "zhong pao shou"), ["重炮手"])
                    self.assertEqual(lookup(index, "qu guang cen ci"), ["屈光参差"])
                    self.assertEqual(lookup(index, "cen ci de"), ["参差的"])
                    self.assertEqual(lookup(index, "diao shi cha"), ["调时差"])
                    self.assertEqual(lookup(index, "tiao shi cha"), ["调时差"])

    def test_surname_readings_keep_existing_spellings_and_respect_word_boundaries(self):
        base = {"entries": [
            ("曾志伟", "ceng zhi wei", 120), ("曾经", "ceng jing", 600),
            ("单独", "dan du", 150), ("仇恨", "chou hen", 320),
        ]}
        full = {"entries": base["entries"] + [
            ("单田芳", "dan tian fang", 100), ("仇兆鳌", "chou zhao ao", 8),
            ("曾宝仪", "ceng bao yi", 300), ("曾宝仪", "zeng bao yi", 20),
            ("曾保义", "zeng bao yi", 100),
        ]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_rime_files(full, root / "fresh", alpha=1.0, base_lex=base)
            write_prebuilt_tables(root / "fresh/dicts", root / "repacked", "test", 1.0)
            for stage in ("fresh", "repacked"):
                with self.subTest(stage=stage):
                    d = root / stage / "dicts"
                    path = d / "songyan_spelling.syki"
                    build(d, path)
                    index = path.read_bytes()
                    self.assertEqual(lookup(index, "zeng zhi wei"), ["曾志伟"])
                    self.assertEqual(lookup(index, "ceng zhi wei"), ["曾志伟"])
                    self.assertEqual(lookup(index, "shan tian fang"), ["单田芳"])
                    self.assertEqual(lookup(index, "dan tian fang"), ["单田芳"])
                    self.assertEqual(lookup(index, "qiu zhao ao"), ["仇兆鳌"])
                    self.assertEqual(lookup(index, "zeng bao yi"), ["曾保义", "曾宝仪"])
                    for missing in ("zeng jing", "shan du", "qiu hen", "zeng ji ze"):
                        self.assertEqual(lookup(index, missing), [])

    def test_prebuilt_tables_refresh_secondary_readings_before_indexing(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            (source / "songyan_base.dict.yaml").write_text(
                "---\nname: base\n...\n了\tle\t7875511\n了\tliao\t99117\n"
                "料\tliao\t4200\n聊\tliao\t2000\n撩\tliao\t200\n",
                encoding="utf-8",
            )
            (source / "songyan_extend.dict.yaml").write_text(
                "---\nname: extend\n...\n了解\tliao jie\t36499\n",
                encoding="utf-8",
            )
            for stage in ("fresh", "repacked"):
                output = Path(directory) / stage
                write_prebuilt_tables(source, output, "test", 1.35)
                source = output / "dicts"
                path = source / "songyan_spelling.syki"
                build(source, path)
                index = path.read_bytes()
                self.assertEqual(lookup(index, "liao"), ["料", "聊", "了", "撩"])
                self.assertEqual(lookup(index, "liao jie"), ["了解"])

    def test_readings_share_prefixes_and_merge_homophones_by_weight(self):
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory)
            (d / "songyan_base.dict.yaml").write_text(
                "---\nname: base\n...\n机\tji\t3500\n急停\tji ting\t1200\n力挺\tli ting\t6000\n",
                encoding="utf-8",
            )
            (d / "songyan_extend.dict.yaml").write_text(
                "---\nname: extend\n...\n机厅\tji ting\t2500\n急停\tji ting\t3000\n"
                "机A\tji ting\t9000\n甲乙\tji\t6000\n",
                encoding="utf-8",
            )
            path = d / "songyan_spelling.syki"
            build(d, path)
            index = path.read_bytes()
            self.assertEqual(lookup(index, "ji"), ["机"])
            self.assertEqual(lookup(index, "ji ting"), ["急停", "机厅"])
            self.assertEqual(lookup(index, "li ting"), ["力挺"])
            self.assertEqual(lookup(index, "ting ji"), [])
