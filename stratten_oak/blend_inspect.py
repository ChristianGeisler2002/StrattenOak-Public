"""Bounded static .blend inventory. Never imports bpy or executes scene content."""

from __future__ import annotations

import argparse
from collections import Counter
from compression import zstd
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import struct


MAX_COMPRESSED_BYTES = 32 * 1024 * 1024
MAX_DECOMPRESSED_BYTES = 128 * 1024 * 1024
MAX_RATIO = 100
MAX_BLOCKS = 250_000
MAX_ELEMENTS = 1_000_000
MAX_DNA_ENTRIES = 65_535
MAX_TEXT_BYTES = 16 * 1024 * 1024
MAX_TEXT_LINES = 65_536
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_INVENTORY_CODES = {
    "OB": "objects", "TX": "texts", "AC": "actions", "VF": "fonts",
    "LI": "libraries", "IM": "images",
}


class BlendInspectionDenied(ValueError):
    """Malformed, unsupported, or over-budget data; no payload in the error."""


@dataclass(slots=True)
class _Block:
    code: str
    schema: int
    pointer: int
    offset: int
    length: int
    count: int


def _deny(reason):
    raise BlendInspectionDenied(reason)


def _decompress(raw):
    if raw.startswith(b"BLENDER"):
        return raw, {"kind": "none", "frames": 0, "ratio": 1.0}
    if not raw.startswith(_ZSTD_MAGIC):
        _deny("UNSUPPORTED_COMPRESSION_OR_MAGIC")
    limit = min(MAX_DECOMPRESSED_BYTES, len(raw) * MAX_RATIO)
    output = bytearray()
    pending = raw
    frames = 0
    skippable_frames = 0
    try:
        while pending:
            frames += 1
            if frames > 256:
                _deny("INVALID_OR_EXCESSIVE_ZSTD_FRAMES")
            if len(pending) >= 4 and 0x184D2A50 <= int.from_bytes(pending[:4], "little") <= 0x184D2A5F:
                if len(pending) < 8:
                    _deny("TRUNCATED_ZSTD_SKIPPABLE_HEADER")
                skip = int.from_bytes(pending[4:8], "little")
                if skip > len(pending) - 8:
                    _deny("TRUNCATED_ZSTD_SKIPPABLE_PAYLOAD")
                pending = pending[8 + skip:]
                skippable_frames += 1
                continue
            if not pending.startswith(_ZSTD_MAGIC):
                _deny("INVALID_OR_EXCESSIVE_ZSTD_FRAMES")
            decoder = zstd.ZstdDecompressor(options={
                zstd.DecompressionParameter.window_log_max: 27,
            })
            incoming = pending
            while True:
                piece = decoder.decompress(
                    incoming, max_length=min(65_536, limit - len(output) + 1)
                )
                incoming = b""
                output.extend(piece)
                if len(output) > limit:
                    _deny("DECOMPRESSION_SIZE_OR_RATIO_LIMIT")
                if decoder.eof:
                    pending = decoder.unused_data
                    break
                if decoder.needs_input:
                    _deny("TRUNCATED_ZSTD_FRAME")
    except zstd.ZstdError as error:
        raise BlendInspectionDenied("MALFORMED_ZSTD_FRAME") from error
    return bytes(output), {
        "kind": "zstd", "frames": frames, "skippable_frames": skippable_frames,
        "ratio": round(len(output) / len(raw), 6),
    }


def _header(data):
    if len(data) < 12 or not data.startswith(b"BLENDER"):
        _deny("INVALID_BLEND_HEADER")
    if data[7:9] == b"17":
        match = re.fullmatch(rb"BLENDER17-01([vV])([0-9]{4})", data[:17])
        if not match:
            _deny("UNSUPPORTED_EXTENDED_BLEND_HEADER")
        size, pointer_bytes, layout = 17, 8, "extended-17-v01"
        endian, version = match.groups()
    else:
        match = re.fullmatch(rb"BLENDER([_-])([vV])([0-9]{3})", data[:12])
        if not match:
            _deny("UNSUPPORTED_CLASSIC_BLEND_HEADER")
        pointer_flag, endian, version = match.groups()
        size, pointer_bytes, layout = 12, 4 if pointer_flag == b"_" else 8, "classic-12"
    number = int(version)
    return {
        "raw": data[:size].decode("ascii"), "header_bytes": size,
        "pointer_bytes": pointer_bytes,
        "byte_order": "little" if endian == b"v" else "big",
        "version_number": number, "version": f"{number // 100}.{number % 100}",
        "layout": layout,
    }


def _blocks(data, header):
    endian = "<" if header["byte_order"] == "little" else ">"
    extended = header["layout"] == "extended-17-v01"
    pattern = endian + ("4sIQQQ" if extended else (
        "4siQii" if header["pointer_bytes"] == 8 else "4siIii"
    ))
    block_header_size = struct.calcsize(pattern)
    position = header["header_bytes"]
    blocks = []
    while position < len(data):
        if len(blocks) >= MAX_BLOCKS or len(data) - position < block_header_size:
            _deny("BLOCK_COUNT_OR_TRUNCATED_BHEAD")
        parts = struct.unpack_from(pattern, data, position)
        if extended:
            code, schema, pointer, length, count = parts
        else:
            code, length, pointer, schema, count = parts
        if not re.fullmatch(rb"[A-Z0-9_]{2,4}\x00{0,2}", code):
            _deny("INVALID_BLOCK_CODE")
        code = code.rstrip(b"\x00").decode("ascii")
        position += block_header_size
        if (length < 0 or length > MAX_DECOMPRESSED_BYTES
                or schema < 0 or schema > MAX_DNA_ENTRIES
                or count < 0 or count > MAX_ELEMENTS
                or length > len(data) - position):
            _deny("INVALID_BLOCK_LENGTH_SCHEMA_OR_COUNT")
        block = _Block(code, schema, pointer, position, length, count)
        blocks.append(block)
        position += length
        if code == "ENDB":
            if length or count or schema or pointer or position != len(data):
                _deny("INVALID_ENDB_OR_TRAILING_BYTES")
            return blocks
    _deny("MISSING_ENDB")


class _DNA:
    def __init__(self, payload, endian, pointer_bytes):
        self.payload, self.endian, self.pointer_bytes = payload, endian, pointer_bytes
        self.position = 0
        self._marker(b"SDNA")
        self._marker(b"NAME")
        self.names = self._strings(self._number("I"))
        self._align()
        self._marker(b"TYPE")
        self.types = self._strings(self._number("I"))
        self._align()
        self._marker(b"TLEN")
        self.lengths = [self._number("H") for _ in self.types]
        self._align()
        self._marker(b"STRC")
        count = self._number("I")
        if not 1 <= count <= MAX_DNA_ENTRIES:
            _deny("INVALID_DNA_STRUCT_COUNT")
        self.structs = []
        self.by_name = {}
        field_total = 0
        for _ in range(count):
            type_index, field_count = self._number("H"), self._number("H")
            field_total += field_count
            if type_index >= len(self.types) or field_total > MAX_ELEMENTS:
                _deny("INVALID_DNA_TYPE_OR_FIELD_COUNT")
            fields = []
            for _ in range(field_count):
                field_type, field_name = self._number("H"), self._number("H")
                if field_type >= len(self.types) or field_name >= len(self.names):
                    _deny("INVALID_DNA_FIELD_REFERENCE")
                fields.append((field_type, self.names[field_name]))
            entry = (type_index, fields)
            self.structs.append(entry)
            type_name = self.types[type_index]
            if type_name in self.by_name:
                _deny("DUPLICATE_DNA_STRUCT_NAME")
            self.by_name[type_name] = len(self.structs) - 1
        if self.position != len(payload):
            _deny("TRAILING_DNA_BYTES")

    def _number(self, pattern):
        length = struct.calcsize(pattern)
        if self.position + length > len(self.payload):
            _deny("TRUNCATED_DNA_NUMBER")
        number = struct.unpack_from(self.endian + pattern, self.payload, self.position)[0]
        self.position += length
        return number

    def _marker(self, marker):
        if self.payload[self.position:self.position + 4] != marker:
            _deny("INVALID_DNA_MARKER")
        self.position += 4

    def _align(self):
        self.position = (self.position + 3) & ~3
        if self.position > len(self.payload):
            _deny("TRUNCATED_DNA_ALIGNMENT")

    def _strings(self, count):
        if not 1 <= count <= MAX_DNA_ENTRIES:
            _deny("INVALID_DNA_STRING_COUNT")
        values = []
        for _ in range(count):
            end = self.payload.find(b"\x00", self.position, self.position + 1025)
            if end < 0:
                _deny("INVALID_DNA_STRING_LENGTH")
            value = self.payload[self.position:end]
            if not value or any(byte < 32 or byte > 126 for byte in value):
                _deny("INVALID_DNA_STRING")
            values.append(value.decode("ascii"))
            self.position = end + 1
        return values

    def type_name(self, schema):
        return self.types[self.structs[schema][0]]

    def fields(self, schema):
        type_index, entries = self.structs[schema]
        offset, fields = 0, {}
        for field_type, name in entries:
            dimensions = re.findall(r"\[([0-9]+)\]", name)
            if name.count("[") != len(dimensions) or len(dimensions) > 8:
                _deny("INVALID_DNA_ARRAY")
            multiplier = 1
            for dimension in dimensions:
                multiplier *= int(dimension)
                if multiplier < 1 or multiplier > MAX_ELEMENTS:
                    _deny("DNA_ARRAY_SIZE_LIMIT")
            length = (self.pointer_bytes if "*" in name else self.lengths[field_type]) * multiplier
            if length == 0 or offset + length > self.lengths[type_index]:
                _deny("UNSUPPORTED_DNA_FIELD_LAYOUT")
            if name in fields:
                _deny("DUPLICATE_DNA_FIELD_NAME")
            fields[name] = (offset, length, self.types[field_type])
            offset += length
        if offset != self.lengths[type_index]:
            _deny("UNSUPPORTED_DNA_STRUCT_ALIGNMENT")
        return fields


def _id_name(data, block, dna):
    fields = dna.fields(block.schema)
    if "id" not in fields or fields["id"][2] != "ID" or "ID" not in dna.by_name:
        _deny("MISSING_ID_LAYOUT")
    id_offset, id_size, _ = fields["id"]
    id_fields = dna.fields(dna.by_name["ID"])
    if "name[258]" in id_fields:
        name_field = id_fields["name[258]"]
    elif "name[66]" in id_fields:
        name_field = id_fields["name[66]"]
    else:
        _deny("UNSUPPORTED_ID_NAME_LAYOUT")
    offset, length, _ = name_field
    if offset + length > id_size or id_offset + id_size > block.length:
        _deny("INVALID_ID_NAME_BOUNDS")
    value = data[block.offset + id_offset + offset:block.offset + id_offset + offset + length]
    terminator = value.find(b"\x00")
    if terminator < 2 or value[:2] != block.code[:2].encode("ascii"):
        _deny("INVALID_ID_NAME_OR_CODE")
    name = value[2:terminator].decode("utf-8", errors="replace")
    return "".join(character if character.isprintable() else "\ufffd" for character in name)


def _text_digest(data, block, dna, pointers):
    fields = dna.fields(block.schema)
    if "lines" not in fields or "TextLine" not in dna.by_name:
        return {"content_inspection": "PENDING_UNSUPPORTED_TEXT_LAYOUT"}
    start, size, type_name = fields["lines"]
    if type_name != "ListBase" or size != 2 * dna.pointer_bytes:
        _deny("INVALID_TEXT_LIST_LAYOUT")
    pointer_pattern = dna.endian + ("Q" if dna.pointer_bytes == 8 else "I")
    pointer = struct.unpack_from(pointer_pattern, data, block.offset + start)[0]
    declared_last = struct.unpack_from(
        pointer_pattern, data, block.offset + start + dna.pointer_bytes
    )[0]
    line_schema = dna.by_name["TextLine"]
    line_fields = dna.fields(line_schema)
    required = {"*next", "*line", "len"}
    if not required.issubset(line_fields):
        return {"content_inspection": "PENDING_UNSUPPORTED_TEXTLINE_LAYOUT"}
    if (line_fields["*next"][1] != dna.pointer_bytes
            or line_fields["*line"][1] != dna.pointer_bytes
            or line_fields["len"][1:] != (4, "int")):
        _deny("INVALID_TEXTLINE_FIELD_LAYOUT")
    digest, seen, byte_count = hashlib.sha256(), set(), 0
    last = 0
    while pointer:
        if pointer in seen or len(seen) >= MAX_TEXT_LINES:
            _deny("TEXT_POINTER_CYCLE_OR_LINE_LIMIT")
        seen.add(pointer)
        last = pointer
        line = pointers.get(pointer)
        if line is None or line.schema != line_schema or line.count != 1:
            _deny("INVALID_TEXTLINE_POINTER")
        length_offset = line_fields["len"][0]
        length = struct.unpack_from(dna.endian + "i", data, line.offset + length_offset)[0]
        content_pointer = struct.unpack_from(
            pointer_pattern, data, line.offset + line_fields["*line"][0]
        )[0]
        content = pointers.get(content_pointer)
        if length < 0 or length > MAX_TEXT_BYTES - byte_count:
            _deny("TEXT_CONTENT_SIZE_LIMIT")
        if length and (content is None or content.code != "DATA" or length > content.length):
            _deny("INVALID_TEXT_CONTENT_POINTER_OR_LENGTH")
        if seen and len(seen) > 1:
            digest.update(b"\n")
        if length:
            digest.update(data[content.offset:content.offset + length])
        byte_count += length
        pointer = struct.unpack_from(
            pointer_pattern, data, line.offset + line_fields["*next"][0]
        )[0]
    if last != declared_last:
        _deny("INVALID_TEXT_LIST_LAST_POINTER")
    return {
        "content_inspection": "HASHED_ONLY_NOT_REVIEWED",
        "line_count": len(seen), "content_bytes_excluding_newlines": byte_count,
        "content_sha256_lf_joined": digest.hexdigest(),
    }


def inspect_blend(path):
    """Inspect only an explicitly supplied imported copy; never follow assets."""
    path = Path(path)
    with path.open("rb") as source:
        raw = source.read(MAX_COMPRESSED_BYTES + 1)
    if not raw or len(raw) > MAX_COMPRESSED_BYTES:
        _deny("INPUT_SIZE_LIMIT")
    original_hash = hashlib.sha256(raw).hexdigest()
    data, compression = _decompress(raw)
    header = _header(data)
    endian = "<" if header["byte_order"] == "little" else ">"
    blocks = _blocks(data, header)
    dna_blocks = [block for block in blocks if block.code == "DNA1"]
    if len(dna_blocks) != 1:
        _deny("EXACTLY_ONE_DNA1_REQUIRED")
    dna_block = dna_blocks[0]
    dna = _DNA(data[dna_block.offset:dna_block.offset + dna_block.length], endian, header["pointer_bytes"])
    inventories = {name: [] for name in _INVENTORY_CODES.values()}
    pointers = {}
    duplicates = set()
    type_counts = Counter()
    for block in blocks:
        if block.schema >= len(dna.structs):
            _deny("BHEAD_SCHEMA_OUT_OF_RANGE")
        if block.schema:
            type_index, _ = dna.structs[block.schema]
            if block.count * dna.lengths[type_index] > block.length:
                _deny("BLOCK_ELEMENT_LENGTH_MISMATCH")
            type_counts[dna.type_name(block.schema)] += block.count
        if block.pointer and block.code not in {"REND", "TEST", "GLOB", "DNA1", "ENDB"}:
            if block.pointer in pointers:
                duplicates.add(block.pointer)
            else:
                pointers[block.pointer] = block
    # Ambiguous serialized addresses are never used for content traversal.
    for pointer in duplicates:
        del pointers[pointer]
    for block in blocks:
        category = _INVENTORY_CODES.get(block.code)
        if category:
            if block.count != 1:
                _deny("ID_BLOCK_MUST_HAVE_ONE_ELEMENT")
            entry = {
                "name": _id_name(data, block, dna),
                "datablock_sha256": hashlib.sha256(
                    data[block.offset:block.offset + block.length]
                ).hexdigest(),
            }
            if category == "texts":
                entry.update(_text_digest(data, block, dna, pointers))
                entry["script_review"] = "PENDING"
            inventories[category].append(entry)
    for entries in inventories.values():
        entries.sort(key=lambda item: item["name"])
    return {
        "inspection_kind": "STATIC_OFFLINE_NO_BLENDER_EXECUTION",
        "source_name": path.name, "source_sha256": original_hash,
        "source_bytes": len(raw), "decompressed_bytes": len(data),
        "compression": compression, "header": header,
        "block_count": len(blocks), "block_codes": dict(sorted(Counter(block.code for block in blocks).items())),
        "sdna": {"types": len(dna.types), "names": len(dna.names), "structs": len(dna.structs)},
        "inventory_counts": {name: len(entries) for name, entries in inventories.items()},
        "inventories": inventories,
        "risk_flags": {
            "embedded_text_present": bool(inventories["texts"]),
            "driver_struct_elements": type_counts["ChannelDriver"],
            "animation_data_elements": type_counts["AnimData"],
            "fcurve_elements": type_counts["FCurve"],
            "ambiguous_serialized_pointer_count": len(duplicates),
            "embedded_scripts_review": "PENDING",
            "driver_expressions_review": "PENDING",
            "movement_controller_ownership": "PENDING",
            "external_asset_paths_review": "PENDING_NOT_FOLLOWED",
            "automatic_script_execution_setting": "PENDING_RUNTIME_ENFORCEMENT",
        },
        "validation": {
            "bounded_decompression": "PASS_STATIC",
            "bhead_lengths_counts_pointer_width": "PASS_STATIC",
            "sdna_references_and_inventory_layouts": "PASS_STATIC",
            "general_pointer_graph": "PENDING_NOT_DEREFERENCED",
            "source_open_mode": "rb",
            "scene_bindings": "PENDING",
            "visual_qa": "PENDING",
            "runtime_resource_isolation": "PENDING",
        },
        "limits": {
            "input_bytes": MAX_COMPRESSED_BYTES, "decompressed_bytes": MAX_DECOMPRESSED_BYTES,
            "ratio": MAX_RATIO, "blocks": MAX_BLOCKS, "text_bytes_per_datablock": MAX_TEXT_BYTES,
        },
        "notice": "Names are untrusted scene data. No raw text bodies, asset paths, coordinates, or bindings are emitted.",
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="Trusted operator-selected imported scene copy")
    parser.add_argument("--output", required=True, type=Path, help="New JSON inventory path")
    args = parser.parse_args(argv)
    # Never overwrite the input or an existing report/artifact.
    if args.input.resolve() == args.output.resolve() or args.output.exists():
        parser.error("Output must be a new file distinct from the imported scene")
    try:
        report = inspect_blend(args.input)
        with args.output.open("x", encoding="utf-8") as destination:
            json.dump(report, destination, indent=2, ensure_ascii=True)
            destination.write("\n")
    except (BlendInspectionDenied, OSError) as error:
        parser.exit(2, f"Static inspection denied: {type(error).__name__}: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
