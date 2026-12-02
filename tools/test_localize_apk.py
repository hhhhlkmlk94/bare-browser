#!/usr/bin/env python3
"""Unit tests and translation validation for tools/localize-apk.py."""

import importlib.util
import json
import os
import re
import struct
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TRANS_DIR = os.path.join(ROOT, "localization", "zh-cn")

spec = importlib.util.spec_from_file_location(
    "localize_apk", os.path.join(ROOT, "tools", "localize-apk.py")
)
localize_apk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(localize_apk)

PRINTF_RE = re.compile(
    r"%(?:[0-9]+\$)?[-#+0,(]*(?:\d+)?(?:\.\d+)?[sdfoxXeEgGcCbBhHaAtT%]"
)
DOLLAR_RE = re.compile(r"\$[1-9]")
TAG_RE = re.compile(r"</?[A-Za-z][A-Za-z0-9_:-]*(?:\s[^>]*)?>")


def _build_string_pool(strings, style_count=0):
    hdr_size = 28
    offsets = []
    data = bytearray()
    for s in strings:
        offsets.append(len(data))
        data.extend(localize_apk._encode_utf8_pool_entry(s))
    str_data = localize_apk._pad4(bytes(data))
    style_offsets = struct.pack(f"<{style_count}I", *([0] * style_count)) if style_count else b""
    styles_tail = (b"\xff\xff\xff\xff" * style_count) if style_count else b""
    strings_start = hdr_size + 4 * (len(strings) + style_count)
    styles_start = (strings_start + len(str_data)) if style_count else 0
    body = (
        struct.pack(f"<{len(offsets)}I", *offsets)
        + style_offsets
        + str_data
        + styles_tail
    )
    body = localize_apk._pad4(body)
    total_size = hdr_size + len(body)
    hdr = struct.pack(
        "<HHIIIIII",
        localize_apk.RES_STRING_POOL_TYPE,
        hdr_size,
        total_size,
        len(strings),
        style_count,
        localize_apk.UTF8_FLAG,
        strings_start,
        styles_start,
    )
    return hdr + body


def _make_config(lang: bytes, cty: bytes) -> bytes:
    cfg = bytearray(64)
    struct.pack_into("<I", cfg, 0, 64)
    cfg[8:10] = lang
    cfg[10:12] = cty
    return bytes(cfg)


def _build_dense_simple_type(tid: int, lang: bytes, cty: bytes, entries: dict, ecnt: int) -> bytes:
    chdr = 20 + 64
    offsets = [localize_apk.NO_ENTRY] * ecnt
    payload = bytearray()
    for idx in sorted(entries):
        key_idx, str_idx = entries[idx]
        offsets[idx] = len(payload)
        payload.extend(struct.pack("<HHI", 8, 0, key_idx))
        payload.extend(struct.pack("<HBBI", 8, 0, localize_apk.TYPE_STRING, str_idx))
    payload_padded = localize_apk._pad4(bytes(payload))
    estart = chdr + 4 * ecnt
    total = estart + len(payload_padded)
    hdr = bytearray(chdr)
    struct.pack_into("<HHI", hdr, 0, localize_apk.RES_TABLE_TYPE_TYPE, chdr, total)
    hdr[8] = tid
    struct.pack_into("<II", hdr, 12, ecnt, estart)
    hdr[20:chdr] = _make_config(lang, cty)
    return bytes(hdr) + struct.pack(f"<{ecnt}I", *offsets) + payload_padded


def _build_dense_plurals_type(tid: int, lang: bytes, cty: bytes, entries: dict, ecnt: int) -> bytes:
    chdr = 20 + 64
    offsets = [localize_apk.NO_ENTRY] * ecnt
    payload = bytearray()
    for idx in sorted(entries):
        key_idx, items = entries[idx]
        offsets[idx] = len(payload)
        payload.extend(struct.pack("<HHIII", 16, 1, key_idx, 0, len(items)))
        for qid, sidx in items:
            payload.extend(struct.pack("<IHBBI", qid, 8, 0, localize_apk.TYPE_STRING, sidx))
    payload_padded = localize_apk._pad4(bytes(payload))
    estart = chdr + 4 * ecnt
    total = estart + len(payload_padded)
    hdr = bytearray(chdr)
    struct.pack_into("<HHI", hdr, 0, localize_apk.RES_TABLE_TYPE_TYPE, chdr, total)
    hdr[8] = tid
    struct.pack_into("<II", hdr, 12, ecnt, estart)
    hdr[20:chdr] = _make_config(lang, cty)
    return bytes(hdr) + struct.pack(f"<{ecnt}I", *offsets) + payload_padded


class LocalizationTest(unittest.TestCase):
    def test_translation_files_valid_and_placeholders_match(self):
        with open(os.path.join(TRANS_DIR, "arsc_strings.json"), encoding="utf-8") as f:
            arsc_strings = json.load(f)
        with open(os.path.join(TRANS_DIR, "arsc_plurals.json"), encoding="utf-8") as f:
            arsc_plurals = json.load(f)
        with open(os.path.join(TRANS_DIR, "pak_strings.json"), encoding="utf-8") as f:
            pak_strings = json.load(f)

        self.assertGreater(len(arsc_strings), 900)
        self.assertEqual(len(arsc_plurals), 9)
        self.assertGreater(len(pak_strings), 250)

        for en, zh in arsc_strings.items():
            self.assertTrue(zh.strip(), f"Empty zh translation for {en!r}")
            self.assertEqual(
                sorted(PRINTF_RE.findall(en)),
                sorted(PRINTF_RE.findall(zh)),
                f"Printf placeholder mismatch for {en!r} -> {zh!r}",
            )
            self.assertEqual(
                sorted(TAG_RE.findall(en)),
                sorted(TAG_RE.findall(zh)),
                f"Tag mismatch for {en!r} -> {zh!r}",
            )

        for item in arsc_plurals:
            for field_en, field_zh in [("one", "zh_one"), ("other", "zh_other")]:
                self.assertTrue(item[field_zh].strip())
                self.assertEqual(
                    sorted(PRINTF_RE.findall(item[field_en])),
                    sorted(PRINTF_RE.findall(item[field_zh])),
                    f"Plural placeholder mismatch idx={item['idx']} ({field_zh})",
                )

        for sid, rec in pak_strings.items():
            en, zh = rec["en"], rec["zh"]
            self.assertTrue(zh.strip(), f"Empty pak translation id={sid}")
            if "plural," in en:
                self.assertIn("plural,", zh, f"Missing ICU plural in id={sid}")
            self.assertEqual(
                sorted(DOLLAR_RE.findall(en)),
                sorted(DOLLAR_RE.findall(zh)),
                f"Dollar placeholder mismatch id={sid}: {en!r} -> {zh!r}",
            )

    def test_patch_arsc_synthetic_roundtrip(self):
        global_strs = ["Styled text", "Hello %1$s 🚀", "Untranslated", "%d tab", "%d tabs"]
        gpool = _build_string_pool(global_strs, style_count=1)
        tpool = _build_string_pool(["plurals", "string"])
        kpool = _build_string_pool(["k0", "k1"])

        pkg_hdr_size = 288
        type_str_off = pkg_hdr_size
        key_str_off = type_str_off + len(tpool)

        str_def = _build_dense_simple_type(2, b"\x00\x00", b"\x00\x00", {0: (0, 1), 1: (0, 2)}, 2)
        str_zh = _build_dense_simple_type(2, b"zh", b"CN", {}, 2)
        pl_def = _build_dense_plurals_type(
            1, b"\x00\x00", b"\x00\x00",
            {0: (1, [(localize_apk.PLURAL_ONE, 3), (localize_apk.PLURAL_OTHER, 4)])},
            1,
        )
        pl_zh = _build_dense_plurals_type(1, b"zh", b"CN", {}, 1)

        pkg_body = tpool + kpool + str_def + str_zh + pl_def + pl_zh
        pkg_hdr = bytearray(pkg_hdr_size)
        struct.pack_into("<HHI", pkg_hdr, 0, localize_apk.RES_TABLE_PACKAGE_TYPE, pkg_hdr_size, pkg_hdr_size + len(pkg_body))
        struct.pack_into("<I", pkg_hdr, 8, 0x7F)
        struct.pack_into("<IIII", pkg_hdr, 268, type_str_off, 0, key_str_off, 0)

        arsc_body = gpool + bytes(pkg_hdr) + pkg_body
        table_hdr = struct.pack("<HHII", localize_apk.RES_TABLE_TYPE, 12, 12 + len(arsc_body), 1)
        arsc = table_hdr + arsc_body

        patched, stats = localize_apk.patch_arsc(
            arsc,
            {"Hello %1$s 🚀": "你好 %1$s 🚀"},
            [{"idx": 0, "zh_one": "%d 个标签页", "zh_other": "%d 个标签页"}],
        )
        self.assertEqual(stats["patched_string_entries"], 1)
        self.assertEqual(stats["patched_plural_entries"], 1)

        parsed_pool = localize_apk.parse_string_pool(patched, 12)
        self.assertEqual(parsed_pool["strings"][0], "Styled text")
        self.assertIn("你好 %1$s 🚀", parsed_pool["strings"])
        self.assertIn("%d 个标签页", parsed_pool["strings"])

    def test_patch_pak_preserves_aliases_and_adds_sorted_ids(self):
        # Entries 10 -> b"ten", 30 -> b"thirty"; alias 20 -> entry_idx 1 (30)
        p1, p2 = b"ten", b"thirty"
        data_start = 12 + 3 * 6 + 1 * 4
        hdr = struct.pack("<IBBBBHH", 5, 1, 0, 0, 0, 2, 1)
        tbl = struct.pack("<HIHIHI", 10, data_start, 30, data_start + len(p1), 0, data_start + len(p1) + len(p2))
        alias = struct.pack("<HH", 20, 1)
        pak = hdr + tbl + alias + p1 + p2

        out_pak, stats = localize_apk.patch_pak(
            pak,
            {"10": {"en": "ten", "zh": "十"}, "15": {"en": "fifteen", "zh": "十五"}},
        )
        self.assertEqual(stats["pak_updated_existing"], 1)
        self.assertEqual(stats["pak_added_new"], 1)

        res_cnt, alias_cnt = struct.unpack_from("<HH", out_pak, 8)
        self.assertEqual(res_cnt, 3)
        self.assertEqual(alias_cnt, 1)
        # Entry order is now [10, 15, 30], so alias 20 must now point to index 2 (30)
        alias_off = 12 + 4 * 6
        aid, tidx = struct.unpack_from("<HH", out_pak, alias_off)
        self.assertEqual((aid, tidx), (20, 2))


if __name__ == "__main__":
    unittest.main()
