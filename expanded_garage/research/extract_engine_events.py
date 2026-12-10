"""Index the turbo, blow-off and transmission branches of every FH4 car engine event (PG_<engineName>.bank).

Each car root event (event:/Master/Cars/<engineName>) references one shared module of each group in
GLB_CarSource: `TURBO_<class>` (ProductionStreet / ProductionSupercar / Race for stock turbo engines, Modified for
naturally aspirated ones, whose turbo branch only plays with an upgrade) and `Transmission_<shifter><Street|Race>_
<Front|Rear>` (the gearbox on the engine's side of the listener). Converted cars borrow a native engineName; the
donor choice (fh4_audio.donor) matches these branches to the source car. Audit:
.scratch/fh4-extra-sound-groups-audit (FH4 0x64 RIFF metadata, EVIB references resolved through the
MasterBank.strings.bank path table). Writes expanded_garage/fh4-engine-events-v1.json.

    python -m expanded_garage.research.extract_engine_events <FH4 media/audio>
"""

import argparse
import json
from pathlib import Path
from struct import iter_unpack, unpack_from

GROUPS = {"turbo": "/Turbo Modules/", "bov": "/BOV Modules/", "transmission": "/Transmissions/"}


def chunks(data, start, end):
    while start < end:
        tag, size = unpack_from("<4sI", data, start)
        offset, stop = start + 8, start + 8 + size
        if stop > end:
            raise ValueError(f"Chunk {tag!r} at {start:#x} overruns its list")
        if tag == b"LIST":
            yield from chunks(data, offset + 4, stop)
        else:
            yield tag, offset, data[offset:stop]
        start = stop + (size & 1)


def bank_metadata(path):
    with path.open("rb") as stream:
        header = stream.read(40)
        if header[:4] != b"RIFF" or header[8:16] != b"FEV FMT " or header[36:40] != b"PROJ":
            raise ValueError(f"Unexpected bank header: {path}")
        if unpack_from("<I", header, 20)[0] != 0x64:
            raise ValueError(f"Unexpected FMOD bank version: {path}")
        return header + stream.read(unpack_from("<I", header, 32)[0] + 36 - len(header))


def varint(data, at):
    first = unpack_from("<H", data, at)[0]
    if first & 0x8000:
        return (first & 0x7fff) | (unpack_from("<H", data, at + 2)[0] << 15), at + 4
    return first, at + 2


def record_array(data, at, width):
    count, offset = varint(data, at)
    if unpack_from("<H", data, offset)[0] != width:
        raise ValueError("Unexpected record width")
    offset += 2
    end = offset + (count >> 1) * width
    return data[offset:end], end


def string_table(path):
    """{GUID bytes: event/bus path} from the master strings bank."""
    header = bank_metadata(path)
    _, _, table = next(x for x in chunks(header, 12, len(header)) if x[0] == b"STDT")
    raw_nodes, offset = record_array(table, 4, 8)
    nodes = list(iter_unpack("<II", raw_nodes))
    guids, offset = record_array(table, offset, 16)
    size, offset = varint(table, offset)
    pool = table[offset:offset + size]
    paths, stack = {}, [(0, "")]
    while stack:
        index, path = stack.pop()
        string_ref, edge_ref = nodes[index]
        if string_ref & 0xffffff != 0xffffff:
            at = string_ref & 0xffffff
            path += pool[at:pool.index(0, at)].decode("utf-8")
        child, count = edge_ref & 0xffffff, edge_ref >> 24
        if not count:
            paths[guids[16 * child:16 * child + 16]] = path
        stack.extend((item, path) for item in range(child, child + count))
    return paths


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("audio", type=Path)
    parser.add_argument("--out", type=Path, default=Path(__file__).resolve().parents[1] / "fh4-engine-events-v1.json")
    args = parser.parse_args()
    banks = args.audio / "fmodopus/x64"
    paths = string_table(banks / "MasterBank.strings.bank")
    events = {}
    for bank in sorted(banks.glob("PG_*.bank")):
        header = bank_metadata(bank)
        targets = {paths.get(payload[16:32], "") for tag, _, payload in chunks(header, 12, len(header))
                   if tag == b"EVIB"}
        record = {group: sorted({t.rsplit("/", 1)[-1] for t in targets if marker in t})
                  for group, marker in GROUPS.items()}
        if len(record["turbo"]) != 1 or len(record["transmission"]) != 1:
            print(f"skip {bank.stem}: {record}")
            continue
        events[bank.stem[3:]] = {group: values[0] if group != "bov" else values for group, values in record.items()}
    args.out.write_text(json.dumps({"format": "fh4-engine-events-v1", "events": events}, indent=1, sort_keys=True)
                        + "\n", encoding="utf-8", newline="\n")
    print(f"{args.out}: {len(events)} engine events")


if __name__ == "__main__":
    main()
