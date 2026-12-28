"""Build the shared Mandarin syllable index used by the on-device typo search.

Usage: python3 builder/build_key_index.py --dicts DIR --out songyan_spelling.syki
"""
from __future__ import annotations

import argparse
import math
from pathlib import Path
import struct
import sys


def build(dictionaries: Path, destination: Path, alpha: float = 1.35, maximum: float = 1e7) -> int:
    """Order the trie breadth first so each parent's children occupy one range.

    Each node has a first-child index, byte offset into the word pool and a
    syllable ID. The next node bounds both ranges, including at the sentinel.
    All keyboard layouts share these canonical syllables.
    """
    rows = []
    symbols = set()
    for name in ("songyan_base.dict.yaml", "songyan_extend.dict.yaml"):
        with (dictionaries / name).open(encoding="utf-8") as f:
            for line in f:
                if line.strip() == "...":
                    break
            for line in f:
                if not line.strip() or line.startswith("#"):
                    continue
                word, reading, weight = line.rstrip("\n").split("\t")[:3]
                # Undo the power transformation used when emitting the Rime tables.
                # The word-length correction reduces the bias toward short fragments.
                probability = (
                    math.log(max(1.0, float(weight)) / maximum) / alpha
                    - 5.20 + 0.35 * (len(word) - 1)
                )
                if 3 <= len(word) <= 4 and probability < -14.5:
                    continue
                if len(word) >= 5 and probability < -13.8:
                    continue
                phones = tuple(map(sys.intern, reading.split()))
                if not 1 <= len(phones) <= 12 or len(phones) != len(word):
                    continue
                if not all(0x3400 <= ord(c) <= 0x9FFF or 0x20000 <= ord(c) <= 0x323AF for c in word):
                    continue
                if not all(x.isascii() and x.isalpha() and x.islower() and len(x) <= 7 for x in phones):
                    continue
                symbols.update(phones)
                rows.append((phones, -probability, word))
    rows.sort()
    vocab = sorted(symbols)
    ids = {s: i for i, s in enumerate(vocab)}
    if not vocab or len(vocab) > 1024:
        raise ValueError("Unexpected number of syllables in Mandarin dictionaries")
    nodes, payload = bytearray(), bytearray()
    node = struct.Struct("<IIH")
    current = [(0, len(rows), 0)]
    depth = 0
    phrases = 0
    while current:
        children = []
        first = len(nodes) // node.size + len(current)
        for lo, hi, token in current:
            nodes.extend(node.pack(first + len(children), len(payload), token))
            taken = set()
            while lo < hi and len(rows[lo][0]) == depth:
                _, cost, word = rows[lo]
                lo += 1
                # Further homophones remain accessible through regular lookup.
                if len(taken) == 8 or word in taken:
                    continue
                raw = word.encode()
                payload.extend(struct.pack("<hB", round(-cost * 256), len(raw)))
                payload.extend(raw)
                phrases += 1
                taken.add(word)
            while lo < hi:
                label = rows[lo][0][depth]
                end = lo + 1
                while end < hi and rows[end][0][depth] == label:
                    end += 1
                children.append((lo, end, ids[label]))
                lo = end
        current = children
        depth += 1
    count = len(nodes) // node.size
    nodes.extend(node.pack(count, len(payload), 0))
    with destination.open("wb") as out:
        out.write(struct.pack("<4sIIII", b"SYKI", 1, len(vocab), count, len(payload)))
        for spelling in vocab:
            out.write(struct.pack("<8s", spelling.encode("ascii")))
        out.write(nodes)
        out.write(payload)
    return phrases


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dicts", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    print(build(args.dicts, args.out), "phrases")
