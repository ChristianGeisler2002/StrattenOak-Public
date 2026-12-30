"""Sacrificial binary fixtures for the static, non-executing scene inspector."""

from compression import zstd
from contextlib import redirect_stderr
import hashlib
import io
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from stratten_oak.blend_inspect import BlendInspectionDenied, inspect_blend, main


def scene_fixture(*, extended=False, pointer_bytes=8, big_endian=False,
                  text=b"raise RuntimeError('UNTRUSTED_TEXT_MUST_NOT_RUN')",
                  cycle=False, content_pointer=0x3000):
    endian = ">" if big_endian else "<"
    pointer = "Q" if pointer_bytes == 8 else "I"
    names = ["name[66]", "id", "*first", "*last", "*next", "*line", "len", "lines"]
    types = ["char", "ID", "Object", "ListBase", "TextLine", "Text", "int"]
    lengths = [1, 66, 66, pointer_bytes * 2, pointer_bytes * 2 + 4,
               66 + pointer_bytes * 2, 4]
    structs = [
        (1, [(0, 0)]), (2, [(1, 1)]),
        (3, [(0, 2), (0, 3)]),
        (4, [(4, 4), (0, 5), (6, 6)]),
        (5, [(1, 1), (3, 7)]),
    ]
    def number(pattern, *values):
        return struct.pack(endian + pattern, *values)
    dna = bytearray(b"SDNANAME" + number("I", len(names)))
    dna += b"".join(name.encode() + b"\0" for name in names)
    dna += b"\0" * ((-len(dna)) % 4)
    dna += b"TYPE" + number("I", len(types))
    dna += b"".join(name.encode() + b"\0" for name in types)
    dna += b"\0" * ((-len(dna)) % 4)
    dna += b"TLEN" + number("H" * len(lengths), *lengths)
    dna += b"\0" * ((-len(dna)) % 4)
    dna += b"STRC" + number("I", len(structs))
    for type_index, fields in structs:
        dna += number("HH", type_index, len(fields))
        for field in fields:
            dna += number("HH", *field)
    def block(code, payload=b"", *, schema=0, address=0, count=1):
        code = code.ljust(4, b"\0")
        if extended:
            header = number("4sIQQQ", code, schema, address, len(payload), count)
        else:
            header = number("4si" + pointer + "ii", code, len(payload), address, schema, count)
        return header + payload
    header = (b"BLENDER17-01" + (b"V" if big_endian else b"v") + b"0502"
              if extended else b"BLENDER" + (b"-" if pointer_bytes == 8 else b"_")
              + (b"V" if big_endian else b"v") + b"402")
    object_data = b"OBDesk\0".ljust(66, b"\0")
    text_data = b"TXreview_me.py\0".ljust(66, b"\0") + number(pointer * 2, 0x2000, 0x2000)
    line_data = number(pointer * 2 + "i", 0x2000 if cycle else 0, content_pointer, len(text))
    return (header + block(b"OB", object_data, schema=1, address=0x1000)
            + block(b"TX", text_data, schema=4, address=0x4000)
            + block(b"DATA", line_data, schema=3, address=0x2000)
            + block(b"DATA", text, address=0x3000)
            + block(b"DNA1", bytes(dna)) + block(b"ENDB", count=0))


class BlendInspectorTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="blend-test-", dir=Path.cwd())
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "quarantined.blend"

    def inspect(self, data):
        self.path.write_bytes(data)
        return inspect_blend(self.path)

    def denied(self, data, expected=None):
        with self.assertRaises(BlendInspectionDenied) as raised:
            self.inspect(data)
        if expected:
            self.assertEqual(expected, str(raised.exception))

    def test_raw_classic_pointer_widths_endian_and_extended_header(self):
        for kwargs in ({}, {"pointer_bytes": 4}, {"big_endian": True},
                       {"pointer_bytes": 4, "big_endian": True},
                       {"extended": True}, {"extended": True, "big_endian": True}):
            with self.subTest(**kwargs):
                report = self.inspect(scene_fixture(**kwargs))
                self.assertEqual(1, report["inventory_counts"]["objects"])
                self.assertEqual("Desk", report["inventories"]["objects"][0]["name"])
                self.assertEqual("PENDING", report["validation"]["scene_bindings"])
                self.assertEqual("PENDING", report["validation"]["visual_qa"])

    def test_zstd_multiple_frames_and_seektable_are_bounded(self):
        raw = scene_fixture(extended=True)
        compressed = zstd.compress(raw[:100]) + zstd.compress(raw[100:])
        seektable = bytes.fromhex("5e2a4d18") + struct.pack("<I", 3) + b"abc"
        report = self.inspect(compressed + seektable)
        self.assertEqual(3, report["compression"]["frames"])
        self.assertEqual(1, report["compression"]["skippable_frames"])
        self.assertEqual(len(raw), report["decompressed_bytes"])

    def test_text_is_hashed_without_execution_or_body_disclosure(self):
        body = b"raise RuntimeError('THIS_IS_NOT_A_COMMAND')"
        report = self.inspect(scene_fixture(text=body))
        text = report["inventories"]["texts"][0]
        self.assertEqual(hashlib.sha256(body).hexdigest(), text["content_sha256_lf_joined"])
        self.assertEqual(1, text["line_count"])
        self.assertEqual("PENDING", text["script_review"])
        self.assertNotIn("THIS_IS_NOT_A_COMMAND", json.dumps(report))
        self.assertTrue(report["risk_flags"]["embedded_text_present"])

    def test_compression_bomb_and_absolute_size_limits(self):
        self.denied(zstd.compress(b"A" * 100_000), "DECOMPRESSION_SIZE_OR_RATIO_LIMIT")
        with patch("stratten_oak.blend_inspect.MAX_COMPRESSED_BYTES", 64):
            self.denied(b"A" * 65, "INPUT_SIZE_LIMIT")
        with patch("stratten_oak.blend_inspect.MAX_DECOMPRESSED_BYTES", 64):
            self.denied(zstd.compress(scene_fixture()), "DECOMPRESSION_SIZE_OR_RATIO_LIMIT")

    def test_malformed_truncated_and_trailing_zstd_deny(self):
        self.denied(bytes.fromhex("28b52ffd") + b"not-a-frame")
        self.denied(zstd.compress(scene_fixture())[:-4])
        self.denied(zstd.compress(scene_fixture()) + b"unexpected")
        self.denied(zstd.compress(scene_fixture()) + bytes.fromhex("5e2a4d18") + b"\0")

    def test_truncated_and_missing_end_blocks_deny(self):
        raw = scene_fixture()
        self.denied(raw[:-1], "BLOCK_COUNT_OR_TRUNCATED_BHEAD")
        self.denied(raw[:-24], "MISSING_ENDB")
        self.denied(raw + b"x", "INVALID_ENDB_OR_TRAILING_BYTES")
        with patch("stratten_oak.blend_inspect.MAX_BLOCKS", 2):
            self.denied(raw, "BLOCK_COUNT_OR_TRUNCATED_BHEAD")

    def test_invalid_length_count_schema_and_header_deny(self):
        raw = bytearray(scene_fixture())
        for offset, value, expected in (
            (16, -1, "INVALID_BLOCK_LENGTH_SCHEMA_OR_COUNT"),
            (16, 10_000_000, "INVALID_BLOCK_LENGTH_SCHEMA_OR_COUNT"),
            (28, 60_000, "BHEAD_SCHEMA_OUT_OF_RANGE"),
            (32, 1_000_001, "INVALID_BLOCK_LENGTH_SCHEMA_OR_COUNT"),
        ):
            with self.subTest(offset=offset, value=value):
                changed = bytearray(raw)
                struct.pack_into("<i", changed, offset, value)
                self.denied(bytes(changed), expected)
        self.denied(b"BLENDER17-99v0502" + bytes(raw[17:]),
                    "UNSUPPORTED_EXTENDED_BLEND_HEADER")

    def test_invalid_text_pointer_cycle_and_unmapped_pointer_deny(self):
        self.denied(scene_fixture(cycle=True), "TEXT_POINTER_CYCLE_OR_LINE_LIMIT")
        self.denied(scene_fixture(content_pointer=0xDEAD),
                    "INVALID_TEXT_CONTENT_POINTER_OR_LENGTH")

    def test_id_prefix_and_dna_reference_malformations_deny(self):
        raw = scene_fixture()
        self.denied(raw.replace(b"OBDesk", b"TXDesk", 1), "INVALID_ID_NAME_OR_CODE")
        self.denied(raw.replace(b"SDNANAME", b"SDNAFAIL", 1), "INVALID_DNA_MARKER")
        self.denied(raw.replace(b"name[66]", b"name[00]", 1), "DNA_ARRAY_SIZE_LIMIT")

    def test_cli_preserves_import_and_refuses_overwriting_any_existing_output(self):
        raw = scene_fixture(extended=True)
        self.path.write_bytes(raw)
        report = self.path.with_suffix(".json")
        before = hashlib.sha256(raw).hexdigest()
        self.assertEqual(0, main([str(self.path), "--output", str(report)]))
        self.assertEqual(before, hashlib.sha256(self.path.read_bytes()).hexdigest())
        saved_report = report.read_bytes()
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main([str(self.path), "--output", str(report)])
        self.assertEqual(saved_report, report.read_bytes())
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main([str(self.path), "--output", str(self.path)])
        self.assertEqual(before, hashlib.sha256(self.path.read_bytes()).hexdigest())


if __name__ == "__main__":
    unittest.main()
