"""Binary wire-format encoder/decoder for ``BranchFrequenciesProto``.

Schema (``propeller/branch_frequencies.proto`` in google/llvm-propeller)::

    edition = "2023";
    package propeller;

    message TakenBranchCount { uint64 source = 1; uint64 dest = 2; int64 count = 3; }
    message NotTakenBranchCount { uint64 address = 1; int64 count = 2; }
    message BranchFrequenciesProto {
      repeated TakenBranchCount taken_counts = 1;
      repeated NotTakenBranchCount not_taken_counts = 2;
    }

``generate_propeller_profiles`` reads the file with
``google::protobuf::ParseFromIstream`` (binary wire format, *not* textproto),
so this module emits the standard protobuf binary encoding directly without
needing protoc or the edition-2023 runtime.
"""

from __future__ import annotations

from typing import Optional

from .model import BranchFrequencies


class ProtoError(ValueError):
    """Raised for malformed protobuf wire data."""


def encode_varint(value: int) -> bytes:
    """Encode an unsigned or signed 64-bit integer as a base-128 varint."""
    if value < 0:
        value &= (1 << 64) - 1
    if value >= (1 << 64):
        raise ProtoError(f"varint value out of range: {value}")
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _length_delimited(field_number: int, payload: bytes) -> bytes:
    return encode_varint((field_number << 3) | 2) + encode_varint(len(payload)) + payload


def _varint_field(field_number: int, value: int) -> bytes:
    return encode_varint(field_number << 3) + encode_varint(value)


def encode_branch_frequencies(frequencies: BranchFrequencies) -> bytes:
    """Serialize ``BranchFrequencies`` as a ``BranchFrequenciesProto``."""
    taken, not_taken = frequencies.to_sorted()
    out = bytearray()
    for branch in taken:
        payload = (
            _varint_field(1, branch.source)
            + _varint_field(2, branch.dest)
            + _varint_field(3, branch.count)
        )
        out += _length_delimited(1, payload)
    for branch in not_taken:
        payload = _varint_field(1, branch.address) + _varint_field(2, branch.count)
        out += _length_delimited(2, payload)
    return bytes(out)


def _decode_varint(data: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while True:
        if pos >= len(data):
            raise ProtoError("truncated varint")
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7
        if shift >= 70:
            raise ProtoError("varint too long")


def _signed64(value: int) -> int:
    return value - (1 << 64) if value >= (1 << 63) else value


def _skip_value(data: bytes, pos: int, wire: int) -> int:
    """Skip one field value of ``wire`` type starting at ``pos``."""
    if wire == 0:
        _, pos = _decode_varint(data, pos)
    elif wire == 1:
        pos += 8
    elif wire == 2:
        length, pos = _decode_varint(data, pos)
        pos += length
    elif wire == 5:
        pos += 4
    else:
        raise ProtoError(f"unsupported wire type {wire}")
    if pos > len(data):
        raise ProtoError("truncated field")
    return pos


def _parse_taken(payload: bytes) -> tuple[int, int, int]:
    pos = 0
    source = dest = count = 0
    while pos < len(payload):
        tag, pos = _decode_varint(payload, pos)
        field, wire = tag >> 3, tag & 7
        if field == 0:
            raise ProtoError("invalid field number 0 in TakenBranchCount")
        if wire != 0:
            pos = _skip_value(payload, pos, wire)
            continue
        value, pos = _decode_varint(payload, pos)
        if field == 1:
            source = value
        elif field == 2:
            dest = value
        elif field == 3:
            count = _signed64(value)
    return source, dest, count


def _parse_not_taken(payload: bytes) -> tuple[int, int]:
    pos = 0
    address = count = 0
    while pos < len(payload):
        tag, pos = _decode_varint(payload, pos)
        field, wire = tag >> 3, tag & 7
        if field == 0:
            raise ProtoError("invalid field number 0 in NotTakenBranchCount")
        if wire != 0:
            pos = _skip_value(payload, pos, wire)
            continue
        value, pos = _decode_varint(payload, pos)
        if field == 1:
            address = value
        elif field == 2:
            count = _signed64(value)
    return address, count


def decode_branch_frequencies(data: bytes) -> BranchFrequencies:
    """Decode ``BranchFrequenciesProto`` bytes back into a model object."""
    frequencies = BranchFrequencies()
    pos = 0
    while pos < len(data):
        tag, pos = _decode_varint(data, pos)
        field, wire = tag >> 3, tag & 7
        if field == 0:
            raise ProtoError("invalid field number 0")
        if wire != 2:
            # Unknown scalar/64-bit/32-bit fields are skipped, matching
            # protobuf forward compatibility.
            pos = _skip_value(data, pos, wire)
            continue
        length, pos = _decode_varint(data, pos)
        if pos + length > len(data):
            raise ProtoError("truncated length-delimited field")
        payload = data[pos : pos + length]
        pos += length
        if field == 1:
            source, dest, count = _parse_taken(payload)
            frequencies.add_taken(source, dest, count)
        elif field == 2:
            address, count = _parse_not_taken(payload)
            frequencies.add_not_taken(address, count)
        # Unknown length-delimited fields are ignored.
    return frequencies


def format_textproto(frequencies: BranchFrequencies) -> str:
    """Human-readable protobuf text format (for debugging; not fed to Propeller)."""
    taken, not_taken = frequencies.to_sorted()
    lines: list[str] = []
    for branch in taken:
        lines.append(
            f"taken_counts {{ source: {branch.source} dest: {branch.dest} "
            f"count: {branch.count} }}"
        )
    for branch in not_taken:
        lines.append(
            f"not_taken_counts {{ address: {branch.address} count: {branch.count} }}"
        )
    return "\n".join(lines) + ("\n" if lines else "")


def write_branch_frequencies(path: str, frequencies: BranchFrequencies) -> None:
    with open(path, "wb") as fh:
        fh.write(encode_branch_frequencies(frequencies))


def read_branch_frequencies(path: str) -> BranchFrequencies:
    with open(path, "rb") as fh:
        return decode_branch_frequencies(fh.read())
