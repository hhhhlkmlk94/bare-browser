#!/usr/bin/env python3
"""Patch Bare Browser arm64-v8a APK with Simplified Chinese (zh-CN) resources.

Updates two binary resource containers inside the APK without altering DEX code,
native libraries, AndroidManifest.xml, obfuscated resource IDs, or bundled CRX assets:
  1. resources.arsc: Adds Simplified Chinese strings/plurals into the existing
     zh-CN ResTable_type chunks and appends UTF-8 entries to the global string pool.
  2. assets/locales/zh-CN.pak: Adds/replaces missing Simplified Chinese Chromium
     UI & offline mini-game strings in the DataPack v5 binary archive.
"""

from __future__ import annotations

import argparse
import json
import os
import struct
import zipfile
from typing import Dict, List, Tuple

RES_STRING_POOL_TYPE = 0x0001
RES_TABLE_TYPE = 0x0002
RES_TABLE_PACKAGE_TYPE = 0x0200
RES_TABLE_TYPE_TYPE = 0x0201

UTF8_FLAG = 1 << 8
FLAG_COMPLEX = 0x0001
TYPE_STRING = 0x03
NO_ENTRY = 0xFFFFFFFF

PLURAL_ONE = 0x01000006   # 16777222
PLURAL_OTHER = 0x01000004  # 16777220


def _decode_utf8_len(buf: bytes, pos: int) -> Tuple[int, int]:
    val = buf[pos]
    pos += 1
    if val & 0x80:
        val = ((val & 0x7F) << 8) | buf[pos]
        pos += 1
    return val, pos


def _encode_utf8_len(length: int, max_small: int = 0x7F) -> bytes:
    if length <= max_small:
        return bytes([length])
    return bytes([0x80 | (length >> 8), length & 0xFF])


def _encode_utf8_pool_entry(text: str) -> bytes:
    utf16_units = len(text.encode("utf-16-le")) // 2
    utf8_bytes = text.encode("utf-8")
    return (
        _encode_utf8_len(utf16_units)
        + _encode_utf8_len(len(utf8_bytes))
        + utf8_bytes
        + b"\x00"
    )


def _pad4(data: bytes) -> bytes:
    rem = len(data) % 4
    return data if rem == 0 else data + (b"\x00" * (4 - rem))


def parse_string_pool(buf: bytes, off: int) -> dict:
    ctype, hdr_size, size = struct.unpack_from("<HHI", buf, off)
    if ctype != RES_STRING_POOL_TYPE:
        raise ValueError(f"Expected ResStringPool_header (0x0001), got {ctype:#x}")
    str_cnt, style_cnt, flags, strings_start, styles_start = struct.unpack_from(
        "<IIIII", buf, off + 8
    )
    is_utf8 = bool(flags & UTF8_FLAG)
    offsets = list(struct.unpack_from(f"<{str_cnt}I", buf, off + hdr_size))
    style_offsets = list(
        struct.unpack_from(f"<{style_cnt}I", buf, off + hdr_size + 4 * str_cnt)
    )
    str_base = off + strings_start
    strings: List[str] = []
    for rel in offsets:
        p = str_base + rel
        if is_utf8:
            _, p = _decode_utf8_len(buf, p)
            blen, p = _decode_utf8_len(buf, p)
            strings.append(buf[p : p + blen].decode("utf-8", errors="replace"))
        else:
            clen = struct.unpack_from("<H", buf, p)[0]
            p += 2
            if clen & 0x8000:
                clen = ((clen & 0x7FFF) << 16) | struct.unpack_from("<H", buf, p)[0]
                p += 2
            strings.append(buf[p : p + clen * 2].decode("utf-16-le", errors="replace"))

    str_data_end = (off + styles_start) if style_cnt > 0 else (off + size)
    raw_str_data = buf[str_base:str_data_end]
    raw_styles_tail = buf[str_data_end : off + size] if style_cnt > 0 else b""
    return {
        "hdr_size": hdr_size,
        "size": size,
        "flags": flags,
        "is_utf8": is_utf8,
        "strings": strings,
        "offsets": offsets,
        "style_cnt": style_cnt,
        "style_offsets": style_offsets,
        "raw_hdr": buf[off : off + hdr_size],
        "raw_str_data": raw_str_data,
        "raw_styles_tail": raw_styles_tail,
    }


def append_to_global_pool(pool: dict, new_strings: List[str]) -> Tuple[bytes, int]:
    if not pool["is_utf8"]:
        raise ValueError("Expected UTF-8 global string pool in Bare Browser ARSC")
    if not new_strings:
        raise ValueError("Expected at least one new string to append")

    old_cnt = len(pool["strings"])
    new_cnt = old_cnt + len(new_strings)
    style_cnt = pool["style_cnt"]
    hdr_size = pool["hdr_size"]

    # Append directly after existing raw_str_data (trim trailing null padding carefully)
    # Wait: existing offsets point cleanly within raw_str_data; appending new data after
    # len(raw_str_data) keeps all existing string indices & offsets 100% valid!
    extra_offsets: List[int] = []
    extra_chunks = bytearray()
    cur_base = len(pool["raw_str_data"])
    for s in new_strings:
        extra_offsets.append(cur_base + len(extra_chunks))
        extra_chunks.extend(_encode_utf8_pool_entry(s))

    combined_str_data = _pad4(pool["raw_str_data"] + bytes(extra_chunks))
    all_offsets = pool["offsets"] + extra_offsets

    new_strings_start = hdr_size + 4 * (new_cnt + style_cnt)
    if style_cnt > 0:
        new_styles_start = new_strings_start + len(combined_str_data)
    else:
        new_styles_start = 0

    body = bytearray()
    body.extend(struct.pack(f"<{len(all_offsets)}I", *all_offsets))
    if style_cnt > 0:
        body.extend(struct.pack(f"<{style_cnt}I", *pool["style_offsets"]))
    body.extend(combined_str_data)
    body.extend(pool["raw_styles_tail"])
    padded_body = _pad4(bytes(body))

    total_size = hdr_size + len(padded_body)
    hdr = bytearray(pool["raw_hdr"])
    struct.pack_into(
        "<IIIII",
        hdr,
        8,
        new_cnt,
        style_cnt,
        pool["flags"],
        new_strings_start,
        new_styles_start,
    )
    struct.pack_into("<I", hdr, 4, total_size)
    return bytes(hdr) + padded_body, total_size - pool["size"]


def _is_pure_locale_chunk(buf: bytes, sub: int, lang: bytes, cty: bytes) -> bool:
    cfg_size = struct.unpack_from("<I", buf, sub + 20)[0]
    if buf[sub + 28 : sub + 30] != lang or buf[sub + 30 : sub + 32] != cty:
        return False
    other = bytearray(buf[sub + 24 : sub + 20 + cfg_size])
    other[4:8] = b"\x00\x00\x00\x00"
    return all(b == 0 for b in other)


def _read_dense_simple_entries(buf: bytes, sub: int) -> Tuple[int, Dict[int, Tuple[int, int, int]]]:
    _, chdr, _ = struct.unpack_from("<HHI", buf, sub)
    ecnt, estart = struct.unpack_from("<II", buf, sub + 12)
    offsets = struct.unpack_from(f"<{ecnt}I", buf, sub + chdr)
    base = sub + estart
    out: Dict[int, Tuple[int, int, int]] = {}
    for idx, rel in enumerate(offsets):
        if rel == NO_ENTRY:
            continue
        eoff = base + rel
        _, eflags, key_idx = struct.unpack_from("<HHI", buf, eoff)
        _, _, vtype, vdata = struct.unpack_from("<HBBI", buf, eoff + 8)
        out[idx] = (eflags, key_idx, (vtype << 32) | vdata)
    return ecnt, out


def _patch_dense_simple_type_chunk(
    chunk: bytes, updates: Dict[int, Tuple[int, int]]
) -> bytes:
    """Rebuild dense RES_TABLE_TYPE_TYPE chunk with updates {idx: (key_idx, new_str_idx)}."""
    ctype, chdr, _ = struct.unpack_from("<HHI", chunk, 0)
    ecnt, estart = struct.unpack_from("<II", chunk, 12)
    if estart != chdr + 4 * ecnt:
        raise ValueError(f"Unexpected entriesStart {estart} vs {chdr + 4 * ecnt}")

    old_offsets = list(struct.unpack_from(f"<{ecnt}I", chunk, chdr))
    new_offsets = [NO_ENTRY] * ecnt
    payload = bytearray()

    for idx in range(ecnt):
        if idx in updates:
            key_idx, new_str_idx = updates[idx]
            new_offsets[idx] = len(payload)
            payload.extend(struct.pack("<HHI", 8, 0, key_idx))
            payload.extend(struct.pack("<HBBI", 8, 0, TYPE_STRING, new_str_idx))
        elif old_offsets[idx] != NO_ENTRY:
            eoff = estart + old_offsets[idx]
            new_offsets[idx] = len(payload)
            payload.extend(chunk[eoff : eoff + 16])

    padded_payload = _pad4(bytes(payload))
    new_size = chdr + 4 * ecnt + len(padded_payload)
    hdr = bytearray(chunk[:chdr])
    struct.pack_into("<I", hdr, 4, new_size)
    offset_bytes = struct.pack(f"<{ecnt}I", *new_offsets)
    return bytes(hdr) + offset_bytes + padded_payload


def _patch_dense_plurals_type_chunk(
    chunk: bytes, updates: Dict[int, Tuple[int, List[Tuple[int, int]]]]
) -> bytes:
    """Rebuild dense plurals chunk with updates {idx: (key_idx, [(qty_id, str_idx), ...])}."""
    ctype, chdr, _ = struct.unpack_from("<HHI", chunk, 0)
    ecnt, estart = struct.unpack_from("<II", chunk, 12)
    old_offsets = list(struct.unpack_from(f"<{ecnt}I", chunk, chdr))
    new_offsets = [NO_ENTRY] * ecnt
    payload = bytearray()

    for idx in range(ecnt):
        if idx in updates:
            key_idx, items = updates[idx]
            new_offsets[idx] = len(payload)
            # ResTable_map_entry: size=16, flags=1 (FLAG_COMPLEX), key=key_idx, parent=0, count=len(items)
            payload.extend(struct.pack("<HHIII", 16, FLAG_COMPLEX, key_idx, 0, len(items)))
            for qty_id, str_idx in items:
                payload.extend(struct.pack("<IHBBI", qty_id, 8, 0, TYPE_STRING, str_idx))
        elif old_offsets[idx] != NO_ENTRY:
            eoff = estart + old_offsets[idx]
            _, _, _ = struct.unpack_from("<HHI", chunk, eoff)
            count = struct.unpack_from("<I", chunk, eoff + 12)[0]
            esize = 16 + count * 12
            new_offsets[idx] = len(payload)
            payload.extend(chunk[eoff : eoff + esize])

    padded_payload = _pad4(bytes(payload))
    new_size = chdr + 4 * ecnt + len(padded_payload)
    hdr = bytearray(chunk[:chdr])
    struct.pack_into("<I", hdr, 4, new_size)
    offset_bytes = struct.pack(f"<{ecnt}I", *new_offsets)
    return bytes(hdr) + offset_bytes + padded_payload


def patch_arsc(
    arsc: bytes,
    str_map: Dict[str, str],
    plurals_list: List[dict],
) -> Tuple[bytes, dict]:
    ctype, hdr_size, total_size = struct.unpack_from("<HHI", arsc, 0)
    if ctype != RES_TABLE_TYPE:
        raise ValueError(f"Invalid ARSC header {ctype:#x}")

    global_pool = parse_string_pool(arsc, hdr_size)
    pkg_off = hdr_size + global_pool["size"]
    pkg_type, pkg_hdr, pkg_size = struct.unpack_from("<HHI", arsc, pkg_off)
    if pkg_type != RES_TABLE_PACKAGE_TYPE:
        raise ValueError(f"Expected package chunk, got {pkg_type:#x}")

    type_str_off, _, key_str_off, _ = struct.unpack_from("<IIII", arsc, pkg_off + 268)[:4]
    type_pool = parse_string_pool(arsc, pkg_off + type_str_off)
    key_pool = parse_string_pool(arsc, pkg_off + key_str_off)

    string_tid = type_pool["strings"].index("string") + 1
    plurals_tid = type_pool["strings"].index("plurals") + 1

    # Walk subchunks inside package to locate default & zh-CN string/plurals chunks
    sub_start = pkg_off + key_str_off + key_pool["size"]
    sub = sub_start
    def_str_entries = None
    zh_str_span = None
    zh_str_entries = None
    zh_plurals_span = None

    chunks: List[Tuple[int, int, bytes]] = []  # (orig_off, type_id_or_0, chunk_bytes)
    while sub < pkg_off + pkg_size:
        st, _, ss = struct.unpack_from("<HHI", arsc, sub)
        tid = arsc[sub + 8] if st == RES_TABLE_TYPE_TYPE else 0
        if st == RES_TABLE_TYPE_TYPE and tid == string_tid:
            if _is_pure_locale_chunk(arsc, sub, b"\x00\x00", b"\x00\x00"):
                _, def_str_entries = _read_dense_simple_entries(arsc, sub)
            elif _is_pure_locale_chunk(arsc, sub, b"zh", b"CN"):
                zh_str_span = len(chunks)
                _, zh_str_entries = _read_dense_simple_entries(arsc, sub)
        elif st == RES_TABLE_TYPE_TYPE and tid == plurals_tid:
            if _is_pure_locale_chunk(arsc, sub, b"zh", b"CN"):
                zh_plurals_span = len(chunks)
        chunks.append((sub, st, arsc[sub : sub + ss]))
        sub += ss

    if def_str_entries is None or zh_str_span is None or zh_plurals_span is None:
        raise RuntimeError("Missing expected default/zh-CN string or plurals chunks in ARSC")

    # Collect strings to add
    new_pool_strings: List[str] = []
    pool_dedup: Dict[str, int] = {}
    base_idx = len(global_pool["strings"])

    def alloc_str(s: str) -> int:
        if s not in pool_dedup:
            pool_dedup[s] = base_idx + len(new_pool_strings)
            new_pool_strings.append(s)
        return pool_dedup[s]

    str_updates: Dict[int, Tuple[int, int]] = {}
    matched_keys = set()
    for idx, (eflags, key_idx, typed_val) in def_str_entries.items():
        if idx in zh_str_entries:
            continue
        vtype = typed_val >> 32
        vdata = typed_val & 0xFFFFFFFF
        if vtype != TYPE_STRING or eflags != 0:
            continue
        en_text = global_pool["strings"][vdata]
        if en_text in str_map:
            zh_text = str_map[en_text]
            matched_keys.add(en_text)
            str_updates[idx] = (key_idx, alloc_str(zh_text))

    # Plurals updates: verify key_idx from default plurals chunk
    def_plurals_chunk = None
    for _, st, cb in chunks:
        if st == RES_TABLE_TYPE_TYPE and cb[8] == plurals_tid:
            if _is_pure_locale_chunk(cb, 0, b"\x00\x00", b"\x00\x00"):
                def_plurals_chunk = cb
                break
    if def_plurals_chunk is None:
        raise RuntimeError("Default plurals chunk not found")

    _, def_p_chdr, _ = struct.unpack_from("<HHI", def_plurals_chunk, 0)
    def_p_cnt, def_p_estart = struct.unpack_from("<II", def_plurals_chunk, 12)
    def_p_offs = struct.unpack_from(f"<{def_p_cnt}I", def_plurals_chunk, def_p_chdr)

    plurals_updates: Dict[int, Tuple[int, List[Tuple[int, int]]]] = {}
    for item in plurals_list:
        pidx = int(item["idx"])
        rel = def_p_offs[pidx]
        if rel == NO_ENTRY:
            raise ValueError(f"Plural idx {pidx} not found in default plurals")
        key_idx = struct.unpack_from("<HHI", def_plurals_chunk, def_p_estart + rel)[2]
        zh_one = alloc_str(item["zh_one"])
        zh_other = alloc_str(item["zh_other"])
        plurals_updates[pidx] = (
            key_idx,
            [(PLURAL_ONE, zh_one), (PLURAL_OTHER, zh_other)],
        )

    new_global_pool_bytes, pool_delta = append_to_global_pool(
        global_pool, new_pool_strings
    )

    old_zh_str_chunk = chunks[zh_str_span][2]
    new_zh_str_chunk = _patch_dense_simple_type_chunk(old_zh_str_chunk, str_updates)
    chunks[zh_str_span] = (chunks[zh_str_span][0], RES_TABLE_TYPE_TYPE, new_zh_str_chunk)

    old_zh_plurals_chunk = chunks[zh_plurals_span][2]
    new_zh_plurals_chunk = _patch_dense_plurals_type_chunk(
        old_zh_plurals_chunk, plurals_updates
    )
    chunks[zh_plurals_span] = (
        chunks[zh_plurals_span][0],
        RES_TABLE_TYPE_TYPE,
        new_zh_plurals_chunk,
    )

    pkg_prefix = bytearray(arsc[pkg_off:sub_start])
    pkg_body = b"".join(c[2] for c in chunks)
    new_pkg_size = len(pkg_prefix) + len(pkg_body)
    struct.pack_into("<I", pkg_prefix, 4, new_pkg_size)

    table_hdr = bytearray(arsc[:hdr_size])
    new_arsc = table_hdr + new_global_pool_bytes + bytes(pkg_prefix) + pkg_body
    struct.pack_into("<I", new_arsc, 4, len(new_arsc))

    stats = {
        "arsc_old_size": len(arsc),
        "arsc_new_size": len(new_arsc),
        "new_pool_strings": len(new_pool_strings),
        "patched_string_entries": len(str_updates),
        "matched_string_keys": len(matched_keys),
        "patched_plural_entries": len(plurals_updates),
    }
    return bytes(new_arsc), stats


def patch_pak(pak: bytes, pak_map: Dict[str, dict]) -> Tuple[bytes, dict]:
    ver, enc = struct.unpack_from("<IB", pak, 0)
    if ver != 5:
        raise ValueError(f"Unsupported .pak version: {ver}")
    res_cnt, alias_cnt = struct.unpack_from("<HH", pak, 8)
    hdr_prefix = pak[:8]

    entries_list: List[Tuple[int, bytes]] = []
    pos = 12
    prev_id, prev_off = struct.unpack_from("<HI", pak, pos)
    for _ in range(res_cnt):
        pos += 6
        rid, roff = struct.unpack_from("<HI", pak, pos)
        entries_list.append((prev_id, pak[prev_off:roff]))
        prev_id, prev_off = rid, roff

    entry_map: Dict[int, bytes] = dict(entries_list)
    alias_off = 12 + (res_cnt + 1) * 6
    aliases: List[Tuple[int, int]] = []
    for i in range(alias_cnt):
        aid, target_idx = struct.unpack_from("<HH", pak, alias_off + i * 4)
        target_rid = entries_list[target_idx][0]
        aliases.append((aid, target_rid))

    updated_existing = 0
    added_new = 0
    alias_ids = {aid for aid, _ in aliases}
    for sid, rec in pak_map.items():
        rid = int(sid)
        zh_bytes = rec["zh"].encode("utf-8")
        if rid in entry_map:
            entry_map[rid] = zh_bytes
            updated_existing += 1
        else:
            entry_map[rid] = zh_bytes
            added_new += 1
            if rid in alias_ids:
                aliases = [(a, t) for a, t in aliases if a != rid]
                alias_ids.discard(rid)

    sorted_rids = sorted(entry_map.keys())
    rid_to_idx = {rid: idx for idx, rid in enumerate(sorted_rids)}

    new_res_cnt = len(sorted_rids)
    new_alias_cnt = len(aliases)
    data_start = 12 + (new_res_cnt + 1) * 6 + new_alias_cnt * 4

    res_table = bytearray()
    payload = bytearray()
    for rid in sorted_rids:
        res_table.extend(struct.pack("<HI", rid, data_start + len(payload)))
        payload.extend(entry_map[rid])
    res_table.extend(struct.pack("<HI", 0, data_start + len(payload)))  # sentinel

    alias_table = bytearray()
    for aid, target_rid in aliases:
        alias_table.extend(struct.pack("<HH", aid, rid_to_idx[target_rid]))

    out_pak = (
        hdr_prefix
        + struct.pack("<HH", new_res_cnt, new_alias_cnt)
        + bytes(res_table)
        + bytes(alias_table)
        + bytes(payload)
    )
    return out_pak, {
        "pak_old_entries": res_cnt,
        "pak_new_entries": new_res_cnt,
        "pak_updated_existing": updated_existing,
        "pak_added_new": added_new,
    }


def repack_apk(
    input_apk: str,
    output_apk: str,
    patched_arsc: bytes,
    patched_pak: bytes,
) -> None:
    tmp_out = output_apk + ".tmp"
    with zipfile.ZipFile(input_apk, "r") as zin, zipfile.ZipFile(
        tmp_out, "w"
    ) as zout:
        for info in zin.infolist():
            name = info.filename
            # Drop any existing v1 signature files before re-signing cleanly
            if name.startswith("META-INF/") and name.endswith(
                (".SF", ".RSA", ".DSA", ".EC", "MANIFEST.MF")
            ):
                continue

            new_info = zipfile.ZipInfo(filename=name, date_time=info.date_time)
            new_info.compress_type = info.compress_type
            new_info.create_system = info.create_system
            new_info.external_attr = info.external_attr
            new_info.flag_bits = info.flag_bits & ~0x08

            if name == "resources.arsc":
                new_info.compress_type = zipfile.ZIP_STORED
                zout.writestr(new_info, patched_arsc)
            elif name == "assets/locales/zh-CN.pak":
                new_info.compress_type = zipfile.ZIP_STORED
                zout.writestr(new_info, patched_pak)
            else:
                data = zin.read(name)
                zout.writestr(new_info, data)
    os.replace(tmp_out, output_apk)


def main() -> None:
    parser = argparse.ArgumentParser(description="Localize Bare Browser APK to zh-CN")
    parser.add_argument("--input-apk", required=True)
    parser.add_argument("--output-apk", required=True)
    parser.add_argument("--translations-dir", required=True)
    args = parser.parse_args()

    with open(
        os.path.join(args.translations_dir, "arsc_strings.json"), encoding="utf-8"
    ) as f:
        str_map = json.load(f)
    with open(
        os.path.join(args.translations_dir, "arsc_plurals.json"), encoding="utf-8"
    ) as f:
        plurals_list = json.load(f)
    with open(
        os.path.join(args.translations_dir, "pak_strings.json"), encoding="utf-8"
    ) as f:
        pak_map = json.load(f)

    with zipfile.ZipFile(args.input_apk, "r") as z:
        arsc = z.read("resources.arsc")
        zh_pak = z.read("assets/locales/zh-CN.pak")

    new_arsc, arsc_stats = patch_arsc(arsc, str_map, plurals_list)
    new_pak, pak_stats = patch_pak(zh_pak, pak_map)
    repack_apk(args.input_apk, args.output_apk, new_arsc, new_pak)

    print("Localization summary:")
    for k, v in {**arsc_stats, **pak_stats}.items():
        print(f"  {k}: {v}")


if __name__ == "__main__":
    main()
