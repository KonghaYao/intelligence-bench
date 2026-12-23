import struct
import zlib

from .util import StoreError


MAGIC_V1 = b"SGS1"
MAGIC_V2 = b"SGS2"
HEADER_SIZE = 8
MAX_PAYLOAD = 64 * 1024 * 1024


def header_bytes(version):
    if version == 1:
        return MAGIC_V1 + struct.pack(">I", 1)
    if version == 2:
        return MAGIC_V2 + struct.pack(">I", 2)
    raise ValueError("unsupported segment version %r" % (version,))


def parse_header(data):
    if len(data) < HEADER_SIZE:
        return None, {"offset": 0, "reason": "truncated header"}
    magic = data[:4]
    declared = struct.unpack(">I", data[4:8])[0]
    if magic == MAGIC_V1 and declared == 1:
        return 1, None
    if magic == MAGIC_V2 and declared == 2:
        return 2, None
    return None, {"offset": 0, "reason": "invalid or unsupported segment header"}


def _crc(payload):
    return zlib.crc32(payload) & 0xFFFFFFFF


def encode_frame_v2(seq, key, value):
    if not isinstance(key, (bytes, bytearray)):
        key = str(key).encode("utf-8")
    if not isinstance(value, (bytes, bytearray)):
        value = str(value).encode("utf-8")
    key = bytes(key)
    value = bytes(value)
    payload = (
        struct.pack(">QII", int(seq), len(key), len(value)) + key + value
    )
    if len(payload) > MAX_PAYLOAD:
        raise StoreError("record too large")
    return struct.pack(">I", len(payload)) + payload + struct.pack(">I", _crc(payload))


def encode_frame_v1(key, value):
    if not isinstance(key, (bytes, bytearray)):
        key = str(key).encode("utf-8")
    if not isinstance(value, (bytes, bytearray)):
        value = str(value).encode("utf-8")
    key = bytes(key)
    value = bytes(value)
    payload = struct.pack(">I", len(key)) + key + struct.pack(">I", len(value)) + value
    if len(payload) > MAX_PAYLOAD:
        raise StoreError("record too large")
    return struct.pack(">I", len(payload)) + payload + struct.pack(">I", _crc(payload))


def _decode_payload(payload, version):
    if version == 2:
        if len(payload) < 16:
            raise ValueError("short v2 payload")
        seq, klen, vlen = struct.unpack(">QII", payload[:16])
        expected = 16 + klen + vlen
        if expected != len(payload):
            raise ValueError("v2 length mismatch")
        key = payload[16:16 + klen]
        value = payload[16 + klen:]
        return seq, key, value

    if version == 1:
        if len(payload) < 4:
            raise ValueError("short v1 payload")
        klen = struct.unpack(">I", payload[:4])[0]
        p = 4
        if p + klen + 4 > len(payload):
            raise ValueError("v1 key length out of bounds")
        key = payload[p:p + klen]
        p += klen
        vlen = struct.unpack(">I", payload[p:p + 4])[0]
        p += 4
        if p + vlen != len(payload):
            raise ValueError("v1 value length mismatch")
        value = payload[p:p + vlen]
        return None, key, value

    raise ValueError("unsupported version")


def scan_bytes(data, expected_version=None, base_seq=None):
    version, header_err = parse_header(data)
    if header_err is not None:
        return [], header_err
    if expected_version is not None and version != int(expected_version):
        return [], {
            "offset": 0,
            "reason": "version mismatch: expected %s, got %s"
            % (expected_version, version),
        }

    records = []
    pos = HEADER_SIZE
    index = 0
    size = len(data)
    while pos < size:
        start = pos
        if size - pos < 4:
            return records, {
                "offset": start,
                "reason": "truncated frame length",
            }
        plen = struct.unpack(">I", data[pos:pos + 4])[0]
        if plen < 4 or plen > MAX_PAYLOAD:
            return records, {
                "offset": start,
                "reason": "invalid frame payload length",
            }
        end = pos + 4 + plen + 4
        if end > size:
            seq = None
            if version == 2 and pos + 12 <= size:
                # Best effort sequence report for a torn frame.
                payload_prefix = data[pos + 4:pos + 12]
                if len(payload_prefix) == 8:
                    seq = struct.unpack(">Q", payload_prefix)[0]
            return records, {
                "offset": start,
                "reason": "truncated frame",
                "sequence": seq,
            }

        payload = data[pos + 4:pos + 4 + plen]
        stored_crc = struct.unpack(">I", data[pos + 4 + plen:end])[0]
        actual_crc = _crc(payload)
        seq_hint = None
        if version == 2 and len(payload) >= 8:
            seq_hint = struct.unpack(">Q", payload[:8])[0]
        if stored_crc != actual_crc:
            return records, {
                "offset": start,
                "reason": "crc mismatch",
                "sequence": seq_hint,
            }

        try:
            seq, key, value = _decode_payload(payload, version)
        except ValueError as exc:
            return records, {
                "offset": start,
                "reason": "invalid frame payload: %s" % exc,
                "sequence": seq_hint,
            }

        if version == 1:
            if base_seq is not None:
                seq = int(base_seq) + index
            else:
                seq = None

        records.append(
            {
                "seq": seq,
                "key": key,
                "value": value,
                "offset": start,
                "end": end,
            }
        )
        index += 1
        pos = end

    return records, None


def read_record_at(path, offset, version):
    with open(path, "rb") as fh:
        fh.seek(offset)
        length_bytes = fh.read(4)
        if len(length_bytes) != 4:
            raise StoreError("cannot read frame length at offset %d" % offset)
        plen = struct.unpack(">I", length_bytes)[0]
        if plen < 4 or plen > MAX_PAYLOAD:
            raise StoreError("invalid frame length at offset %d" % offset)
        rest = fh.read(plen + 4)
        if len(rest) != plen + 4:
            raise StoreError("truncated frame at offset %d" % offset)
        payload = rest[:plen]
        stored_crc = struct.unpack(">I", rest[plen:plen + 4])[0]
        if _crc(payload) != stored_crc:
            raise StoreError("crc mismatch at offset %d" % offset)
        seq, key, value = _decode_payload(payload, int(version))
        return seq, key, value
