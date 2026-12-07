"""A compound document built in a test: the container an ``.xls`` workbook's streams are in.

Laid out in order: the FAT's sectors, the directory's, the mini FAT's, the mini stream's, then each stream's own. A
document of fewer sectors than its FAT sector holds ids has its FAT in sector 0 and its directory in sector 1. The
directory's entries are in the order given, their tree the root's child and each one's right sibling in turn, ordered
as the format orders names, shorter first and then by their upper case (MS-CFB 2.6.4), as cfb checks them.
"""

import itertools
import struct
import typing

if typing.TYPE_CHECKING:
    from collections.abc import Mapping

#: A sector id that ends a chain, a free one, and one marking a FAT sector or a DIFAT sector.
END = 0xFFFF_FFFE
FREE = 0xFFFF_FFFF
FAT = 0xFFFF_FFFD
DIFAT = 0xFFFF_FFFC
_SIGNATURE = bytes.fromhex("d0cf11e0a1b11ae1")
_CUTOFF = 4096


def _padded(data: bytes, size: int) -> list[bytes]:
    """Return *data* cut in sectors of *size* bytes, the last padded with zeros: one sector at least."""
    count = max(1, -(-len(data) // size))
    data = data.ljust(count * size, b"\0")
    return [data[at : at + size] for at in range(0, len(data), size)]


def _entry(name: str, kind: int, start: int, size: int, right: int, child: int) -> bytes:
    """Return a directory entry: *name*, its *kind* (5 the root, 2 a stream), its first sector and size, siblings."""
    written = (name + "\0").encode("utf-16-le")
    entry = bytearray(128)
    entry[: len(written)] = written
    struct.pack_into("<HBBIII", entry, 64, len(written), kind, 1, FREE, right, child)
    struct.pack_into("<IQ", entry, 116, start, size)
    return bytes(entry)


def compound(streams: Mapping[str, bytes], *, shift: int = 9, difat: bool = False) -> bytes:
    """Return a compound document of *streams*, by name, in order, its sectors of ``2**shift`` bytes.

    A stream of 4,096 bytes or more is in sectors of its own; a smaller one is in the mini stream, the root's, in mini
    sectors of 64 bytes. ``shift=9`` makes a version 3 document, of 512-byte sectors, and ``shift=12`` a version 4 one,
    of 4,096-byte sectors. With *difat*, the header's DIFAT is chained to a DIFAT sector, the last, its ids free: the
    FAT's sectors are the header's first ids, as the format lists them, so no FAT sector lies past the header's 109.
    """
    size, ids = 1 << shift, (1 << shift) // 4
    mini_data, mini_fat, starts = b"", [], {}
    for name, data in streams.items():
        if len(data) < _CUTOFF:
            count = max(1, -(-len(data) // 64))
            starts[name] = len(mini_fat)
            mini_fat += [*range(len(mini_fat) + 1, len(mini_fat) + count), END]
            mini_data += data.ljust(count * 64, b"\0")
    # The parts after the FAT, in order, each a run of sectors chained in turn: the directory first.
    names = list(streams)
    parts: list[tuple[str, list[bytes]]] = [("directory", _padded(b"\0" * 128 * (1 + len(names)), size))]
    if mini_fat:
        parts += [("mini FAT", _padded(struct.pack(f"<{len(mini_fat)}I", *mini_fat), size))]
        parts += [("mini stream", _padded(mini_data, size))]
    parts += [(name, _padded(data, size)) for name, data in streams.items() if len(data) >= _CUTOFF]
    body_sectors = sum(len(sectors) for _, sectors in parts) + difat
    fats = 1
    while fats * ids < fats + body_sectors:
        fats += 1
    first = {}
    at = fats
    for name, sectors in parts:
        first[name] = at
        at += len(sectors)
    table = [FAT] * fats + [FREE] * (fats * ids - fats)
    for name, sectors in parts:
        for k in range(len(sectors)):
            table[first[name] + k] = first[name] + k + 1 if k + 1 < len(sectors) else END
    if difat:
        table[at] = DIFAT
    # The right siblings in the format's order of names: shorter first, then by their upper case.
    tree = sorted(range(1, len(names) + 1), key=lambda n: (len(names[n - 1].encode("utf-16-le")), names[n - 1].upper()))
    right = dict(itertools.pairwise(tree))
    entries = [
        _entry(
            "Root Entry",
            5,
            first.get("mini stream", END),
            len(mini_data),
            FREE,
            tree[0] if names else FREE,
        )
    ]
    for n, name in enumerate(names, 1):
        start = starts[name] if name in starts else first[name]
        entries.append(_entry(name, 2, start, len(streams[name]), right.get(n, FREE), FREE))
    parts[0] = ("directory", _padded(b"".join(entries), size))
    header = bytearray(512)
    header[:8] = _SIGNATURE
    struct.pack_into("<HHHHH", header, 24, 0x3E, 3 if shift == 9 else 4, 0xFFFE, shift, 6)
    listed = [*range(fats), *[FREE] * (109 - fats)]
    struct.pack_into(
        "<IIIIIIIII",
        header,
        40,
        0 if shift == 9 else len(parts[0][1]),  # a version 3 document counts no directory sector
        fats,
        first["directory"],
        0,
        _CUTOFF,
        first.get("mini FAT", END),
        len(parts[1][1]) if mini_fat else 0,
        at if difat else END,
        1 if difat else 0,
    )
    struct.pack_into("<109I", header, 76, *listed)
    sectors = [struct.pack(f"<{ids}I", *table[at : at + ids]) for at in range(0, fats * ids, ids)]
    sectors += [sector for _, run in parts for sector in run]
    if difat:
        sectors.append(struct.pack(f"<{ids}I", *[FREE] * (ids - 1), END))
    return bytes(header).ljust(size, b"\0") + b"".join(sectors)


def with_word(body: bytes, offset: int, word: int) -> bytes:
    """Return *body* with the little-endian 32-bit word at *offset* replaced by *word*: a tampered document."""
    return body[:offset] + struct.pack("<I", word) + body[offset + 4 :]
