"""FMOD Studio 0x64 bank files as FH4 ships them: RIFF chunks, the strings table (STDT) and GUID renaming.

A bank is `RIFF` `FEV ` holding `FMT ` (version 0x64) and `LIST` `PROJ`, whose chunks (BNKI bank id, object lists
such as EVTS/EVTB events, SNDH pointing at the FSB5 sample bank in `SND `, STDT strings, HASH) are leaf chunks or
nested `LIST`s. Event lookup by path (`event:/Master/Cars/<engineName>`) searches every loaded bank that carries a
string table (FMOD Studio getEvent -> per-bank STDT lookup; fmodstudio.dll 2.x, `.scratch/fmod-re`).

STDT (version 1), counts are FMOD varints (u16, or two u16 with the top bit of the first set for 15+ bits):
  u32 version | nodes: varint(count*2+1) u16 width=8, count x (u32 string, u32 edges) | guids: varint(count*2+1)
  u16 width=16, GUIDs ascending as (u32, u16, u16, 8 bytes) | varint pool size, NUL-terminated edge strings |
  varint count, u24 leaf node of each GUID | varint count, u24 parent of each node (root 0xffffff).
A node's string word is (lower-case first byte << 24) | pool offset (0xffffff: no edge text: the root, or the terminal of a
path that other paths extend, sorted first). Its edge word is (child count << 24) | first child, children
contiguous and ascending by raw first byte, blocks allocated depth first; a leaf has count 0 and its GUID index.
"""

import struct
import uuid

NONE = 0xffffff


# --- RIFF ----------------------------------------------------------------------------------------------------------

def chunks(data, start=12, end=None):
    """[(tag, payload offset, payload, list type or None, children)] of the RIFF body between start and end."""
    end = len(data) if end is None else end
    out = []
    while start < end:
        tag, size = struct.unpack_from("<4sI", data, start)
        body = start + 8
        if body + size > end:
            raise ValueError(f"Chunk {tag!r} at {start:#x} overruns its list")
        if tag == b"LIST":
            kind = data[body:body + 4]
            out.append((tag, body, data[body:body + size], kind, chunks(data, body + 4, body + size)))
        else:
            out.append((tag, body, data[body:body + size], None, None))
        start = body + size + (size & 1)
    return out


def leaf_chunks(tree):
    for tag, offset, payload, kind, children in tree:
        if kind is None:
            yield tag, offset, payload
        else:
            yield from leaf_chunks(children)


def write_chunks(tree):
    """RIFF body bytes from a tree of (tag, payload) leaves and (b"LIST", kind, children) lists."""
    out = bytearray()
    for item in tree:
        if item[0] == b"LIST":
            body = item[1] + write_chunks(item[2])
        else:
            body = item[1]
        out += item[0] + struct.pack("<I", len(body)) + body
        if len(body) & 1:
            out += b"\0"
    return bytes(out)


def editable(tree):
    """The parsed tree as write_chunks input (payloads as bytes, lists as (b"LIST", kind, children))."""
    return [(tag, payload) if kind is None else (b"LIST", kind, editable(children))
            for tag, offset, payload, kind, children in tree]


def read_bank(data):
    """(version, editable PROJ tree, trailing chunks after PROJ such as `SND `) of an FEV bank."""
    if data[:4] != b"RIFF" or data[8:12] != b"FEV ":
        raise ValueError("Not an FMOD Studio bank")
    tree = chunks(data, 12, 8 + struct.unpack_from("<I", data, 4)[0])
    fmt = next(p for t, _, p, k, _ in tree if t == b"FMT ")
    return struct.unpack_from("<I", fmt)[0], editable(tree)


def write_bank(tree):
    body = b"FEV " + write_chunks(tree)
    return b"RIFF" + struct.pack("<I", len(body)) + body


# --- strings table -------------------------------------------------------------------------------------------------

def varint(data, at):
    first = struct.unpack_from("<H", data, at)[0]
    if first & 0x8000:
        return (first & 0x7fff) | (struct.unpack_from("<H", data, at + 2)[0] << 15), at + 4
    return first, at + 2


def put_varint(value):
    if value < 0x8000:
        return struct.pack("<H", value)
    if value >= 1 << 30:
        raise ValueError("FMOD varint out of range")
    return struct.pack("<HH", (value & 0x7fff) | 0x8000, value >> 15)


def guid_key(guid):
    return struct.unpack("<IHH8s", guid)


def read_strings(table):
    """{path: GUID bytes} of an STDT payload, checking its leaf and parent indexes."""
    if struct.unpack_from("<I", table)[0] != 1:
        raise ValueError("Unknown FMOD strings table version")
    count, at = varint(table, 4)
    if struct.unpack_from("<H", table, at)[0] != 8:
        raise ValueError("Unexpected strings node width")
    at += 2
    nodes = list(struct.iter_unpack("<II", table[at:at + 8 * (count >> 1)]))
    at += 8 * (count >> 1)
    count, at = varint(table, at)
    if struct.unpack_from("<H", table, at)[0] != 16:
        raise ValueError("Unexpected strings GUID width")
    at += 2
    guids = [table[at + 16 * i:at + 16 * i + 16] for i in range(count >> 1)]
    at += 16 * (count >> 1)
    size, at = varint(table, at)
    pool = table[at:at + size]
    at += size
    count, at = varint(table, at)
    leaf_of = [int.from_bytes(table[at + 3 * i:at + 3 * i + 3], "little") for i in range(count)]
    at += 3 * count
    count, at = varint(table, at)
    parent = [int.from_bytes(table[at + 3 * i:at + 3 * i + 3], "little") for i in range(count)]
    at += 3 * count
    if at != len(table) or len(leaf_of) != len(guids) or len(parent) != len(nodes):
        raise ValueError("FMOD strings table sizes disagree")
    paths = {}

    def text(word):
        offset = word & 0xffffff
        return b"" if offset == NONE else pool[offset:pool.index(0, offset)]

    stack = [(0, b"")]
    while stack:
        index, prefix = stack.pop()
        word, edges = nodes[index]
        path = prefix + text(word)
        first, many = edges & 0xffffff, edges >> 24
        if not many:
            paths[path.decode("utf-8")] = guids[first]
            if leaf_of[first] != index:
                raise ValueError("FMOD strings leaf index disagrees")
            continue
        for child in range(first, first + many):
            if parent[child] != index:
                raise ValueError("FMOD strings parent index disagrees")
            stack.append((child, path))
    if len(paths) != len(guids):
        raise ValueError("FMOD strings table has unreachable GUIDs")
    return paths


def fold(byte):
    """FMOD matches paths case-insensitively: a node's key byte is its first character in lower case
    (MasterBank.strings.bank `G` under `bank:/` keys 0x67)."""
    return byte + 32 if 65 <= byte <= 90 else byte


def write_strings(paths):
    """STDT payload of {path: GUID bytes} (paths unique, GUIDs unique)."""
    items = sorted(paths.items(), key=lambda item: item[0].encode("utf-8"))
    guids = sorted({g for _, g in items}, key=guid_key)
    if len(guids) != len(items):
        raise ValueError("FMOD strings need one GUID per path")
    guid_index = {g: i for i, g in enumerate(guids)}

    # Radix tree: node = [edge text, {first byte or -1: child}, GUID or None]
    root = [b"", {}, None]
    for path, guid in items:
        node, rest = root, path.encode("utf-8")
        while True:
            if not rest:
                if node[2] is not None:
                    raise ValueError(f"Duplicate FMOD path {path}")
                node[2] = guid
                break
            child = node[1].get(fold(rest[0]))
            if child is None:
                node[1][fold(rest[0])] = [rest, {}, guid]
                break
            edge = child[0]
            common = 0
            while common < min(len(edge), len(rest)) and fold(edge[common]) == fold(rest[common]):
                common += 1
            if common < len(edge):          # split the edge
                lower = [edge[common:], child[1], child[2]]
                child[0], child[1], child[2] = edge[:common], {fold(edge[common]): lower}, None
            node, rest = child, rest[common:]

    def kids(node):
        out = []
        if node[2] is not None and node[1]:
            out.append([b"", {}, node[2]])  # terminal of a path other paths extend (FMOD: no edge text, first)
        # Siblings ascend by their raw first byte (`P` before `_`), while the key byte is folded (fold()).
        out += sorted(node[1].values(), key=lambda child: child[0][0])
        return out

    if root[2] is not None:
        raise ValueError("FMOD strings cannot map the empty path")
    nodes, parent, pool = [None], [NONE], bytearray()

    def place(node, index):
        children = kids(node) if node[1] else []
        if not children:
            nodes[index] = (node, guid_index[node[2]], 0)
            return
        first = len(nodes)
        nodes.extend([None] * len(children))
        parent.extend([index] * len(children))
        nodes[index] = (node, first, len(children))
        for offset, child in enumerate(children):
            place(child, first + offset)

    place(root, 0)
    words, leaf_of = [], [None] * len(guids)
    for index, (node, first, many) in enumerate(nodes):
        if node[0]:
            word = (fold(node[0][0]) << 24) | len(pool)
            pool += node[0] + b"\0"
        else:
            word = NONE
        if len(pool) > NONE or first > NONE or many > 0xff:
            raise ValueError("FMOD strings table exceeds its field widths")
        words.append(struct.pack("<II", word, (many << 24) | first))
        if not many:
            leaf_of[first] = index
    out = bytearray(struct.pack("<I", 1))
    out += put_varint(2 * len(words) + 1) + struct.pack("<H", 8) + b"".join(words)
    out += put_varint(2 * len(guids) + 1) + struct.pack("<H", 16) + b"".join(guids)
    out += put_varint(len(pool)) + pool
    out += put_varint(len(leaf_of)) + b"".join(i.to_bytes(3, "little") for i in leaf_of)
    out += put_varint(len(parent)) + b"".join(i.to_bytes(3, "little") for i in parent)
    return bytes(out)


def new_guid(seed):
    """Deterministic GUID bytes (FMOD little-endian layout) for a seed string."""
    return uuid.uuid5(uuid.NAMESPACE_URL, "expanded-garage-fmod:" + seed).bytes_le


# --- car bank clone ------------------------------------------------------------------------------------------------

def bank_meta(path):
    """The bank's bytes up to its sample data (`SND `), enough for chunks(); the whole file when it has none."""
    with open(path, "rb") as handle:
        data = handle.read(64 * 1024)
        while True:
            at = 12
            while at + 8 <= len(data):
                tag, size = struct.unpack_from("<4sI", data, at)
                if tag == b"SND ":
                    return data[:at]
                at += 8 + size + (size & 1)
            more = handle.read(max(len(data), at - len(data) + 8))
            if not more:
                return data
            data += more


def object_ids(tree):
    """IDs an FMOD bank defines: the head of each object LIST's first chunk (EVNT>EVTB, GBUS>GBSB, PMLO>PMLB, ...),
    of each item of a counted collection (CURV, MAP, WAV, CTRL; not PROP values) and of BNKI. Some are derived,
    not version-4 GUIDs (PMLB, SNAB, MAP)."""
    ids = []
    for tag, offset, payload, kind, children in tree:
        if kind is None:
            if tag == b"BNKI":
                ids.append(payload[:16])
            continue
        leaves = [c for c in children if c[3] is None]
        if leaves and leaves[0][0] == b"LCNT":
            ids += [c[2][:16] for c in leaves[1:] if c[0] != b"PROP" and len(c[2]) >= 16]
        elif leaves and kind != b"PROJ" and len(leaves[0][2]) >= 16:
            ids.append(leaves[0][2][:16])
        ids += object_ids(children)
    return ids


def rename_ids(tree, renames):
    """The editable tree with every occurrence of each renamed ID replaced in all metadata payloads (not `SND `),
    the HASH table re-sorted."""
    out = []
    for item in tree:
        if item[0] == b"LIST":
            out.append((b"LIST", item[1], rename_ids(item[2], renames)))
            continue
        tag, payload = item
        if tag != b"SND ":
            for old, new in renames.items():
                payload = payload.replace(old, new)
            if tag == b"HASH" and payload:
                count, at = varint(payload, 0)
                width = struct.unpack_from("<H", payload, at)[0]
                at += 2
                rows = sorted(payload[at + width * i:at + width * (i + 1)] for i in range(count >> 1))
                payload = payload[:at] + b"".join(rows) + payload[at + width * (count >> 1):]
        out.append((tag, payload))
    return out


def kept_ids(owners, donor_bank):
    """IDs a clone of donor_bank keeps, from {ID: {bank names defining it}}: those another bank also defines, except
    MasterBank alone. MasterBank repeats each car's own snapshots (`snapshot:/Car_Multiband/CM_<car>`,
    `snapshot:/Car_CockpitFiltering/CPF_<car>`, their timelines, curves and mixer buses); those are the car's."""
    return {i for i, banks in owners.items() if banks - {donor_bank, "MasterBank"}}


def clone_car_bank(donor, donor_name, name, shared_ids, paths):
    """(bank bytes, {new path: GUID}) of the donor's PG bank under engineName `name`.

    Every ID the donor defines outside shared_ids (kept_ids) gets a new GUID (uuid5 of name and old ID), so donor
    and clone load together; IDs other banks also define (global snapshots, parameters, shared buses) stay. Paths of
    renamed objects (`event:/Master/Cars/<donor>`, `snapshot:/Car_*/<prefix>_<donor>`, `bank:/PG_<donor>`) are
    returned under the new name for the strings bank; the game finds a car's bank and events by engineName."""
    version, tree = read_bank(donor)
    if version != 0x64:
        raise ValueError(f"FMOD bank version {version:#x} is not 0x64")
    mine = set(object_ids(chunks(donor)))
    renames = {old: new_guid(f"{name}:{old.hex()}") for old in sorted(mine - shared_ids)}
    if not renames:
        raise ValueError("Donor bank defines no IDs of its own")
    by_guid = {g: p for p, g in paths.items()}
    new_paths = {}
    for old, new in renames.items():
        path = by_guid.get(old)
        if path is None:
            continue
        renamed = path.replace(donor_name, name)
        if renamed == path or not (path.endswith(donor_name) or path.endswith("PG_" + donor_name)):
            raise ValueError(f"Cannot rename {path} for {name}")
        if renamed in paths:
            raise ValueError(f"{renamed} already exists")
        new_paths[renamed] = new
    if f"event:/Master/Cars/{name}" not in new_paths:
        raise ValueError(f"The donor bank does not define event:/Master/Cars/{donor_name}")
    return write_bank(rename_ids(tree, renames)), new_paths, renames


# --- object copy between banks -------------------------------------------------------------------------------------

def _leaf_bytes(item):
    if item[0] != b"LIST":
        return item[1]
    return b"".join(_leaf_bytes(child) for child in item[2])


def _item_ids(item):
    """IDs an editable collection item defines (its head and nested objects such as a timeline's TRAN)."""
    if item[0] != b"LIST":
        return [item[1][:16]] if item[0] != b"PROP" and len(item[1]) >= 16 else []
    leaves = [c for c in item[2] if c[0] != b"LIST"]
    ids = []
    if leaves and leaves[0][0] == b"LCNT":
        for child in item[2][1:]:
            ids += _item_ids(child)
        return ids
    if leaves and len(leaves[0][1]) >= 16:
        ids.append(leaves[0][1][:16])
    for child in item[2]:
        if child[0] == b"LIST":
            ids += _item_ids(child)
    return ids


def _proj(tree):
    return next(item for item in tree if item[0] == b"LIST" and item[1] == b"PROJ")


def top_objects(tree):
    """({head ID: [(collection kind, item)]} of an editable bank's PROJ collections, {defined ID: head ID}).
    A controller and its curve share one ID (CTRS/CTRL and CRVS/CURV), hence lists."""
    top, owner = {}, {}
    for coll in _proj(tree)[2]:
        if coll[0] != b"LIST" or not coll[2] or coll[2][0][0] != b"LCNT":
            continue
        for item in coll[2][1:]:
            ids = _item_ids(item)
            if not ids:
                continue
            top.setdefault(ids[0], []).append((coll[1], item))
            for i in ids:
                owner.setdefault(i, ids[0])
    return top, owner


def closure(top, owner, roots, keep=frozenset()):
    """Head IDs of the objects reachable from roots by ID reference, not entering `keep` (events left global)."""
    seen, stack = set(), list(roots)
    while stack:
        head = owner.get(stack.pop())
        if head is None or head in seen or head in keep:
            continue
        seen.add(head)
        data = b"".join(_leaf_bytes(item) for _, item in top[head])
        for at in range(len(data) - 15):
            other = owner.get(data[at:at + 16])
            if other is not None and other not in seen and other not in keep:
                stack.append(other)
    return seen


def _rename_item(item, renames):
    if item[0] == b"LIST":
        return (b"LIST", item[1], [_rename_item(c, renames) for c in item[2]])
    payload = item[1]
    for old, new in renames.items():
        payload = payload.replace(old, new)
    return (item[0], payload)


def insert_objects(tree, items):
    """The editable bank tree with [(collection kind, item)] appended to their PROJ collections (counts updated)."""
    proj = _proj(tree)
    by_kind = {}
    for kind, item in items:
        by_kind.setdefault(kind, []).append(item)
    children = []
    for coll in proj[2]:
        if coll[0] == b"LIST" and coll[1] in by_kind:
            old = coll[2][1:] if coll[2] and coll[2][0][0] == b"LCNT" else list(coll[2])
            new = old + by_kind.pop(coll[1])
            coll = (b"LIST", coll[1], [(b"LCNT", struct.pack("<I", len(new)))] + new)
        children.append(coll)
    if by_kind:
        raise ValueError(f"Bank has no collections {sorted(by_kind)}")
    return [(b"LIST", b"PROJ", children) if item is proj else item for item in tree]


def copy_objects(source, dest, roots, name, keep=frozenset(), shared_kinds=(b"PRMS",)):
    """(dest tree, renames, copied {new head: (kind, item)}) with the closure of roots copied from the editable
    source bank. Copies get IDs new_guid(name:old) and every reference to them in dest (an EVIB naming the global
    event) follows. Objects dest already defines are not copied (shared MAPs, parameters: one ID, one object);
    those of shared_kinds (parameters) keep their IDs when copied."""
    top, owner = top_objects(source)
    heads = closure(top, owner, roots, keep)
    have, _ = top_objects(dest)
    renames, shared, own = {}, [], []
    for head in sorted(heads):
        if head in have:
            continue                    # dest already defines it (a shared MAP, parameter): same ID, same object
        for kind, item in top[head]:
            if kind in shared_kinds:
                shared.append((kind, item))
                continue
            own.append((kind, item))
            for i in _item_ids(item):
                renames[i] = new_guid(f"{name}:{i.hex()}")
    items = shared + [(kind, _rename_item(item, renames)) for kind, item in own]
    out = insert_objects(rename_ids(dest, renames), items)
    copied = {}
    for kind, item in items:
        copied.setdefault(_item_ids(item)[0], []).append((kind, item))
    return out, renames, copied


# --- FSB5 (PCM16) --------------------------------------------------------------------------------------------------

FSB5_RATES = {8000: 1, 11000: 2, 11025: 3, 16000: 4, 22050: 5, 24000: 6, 32000: 7, 44100: 8, 48000: 9}


def fsb5_samples(fsb):
    """[(frames, channels, rate index, extra chunk bytes)] of an FSB5's sample headers."""
    version, count, header_size = struct.unpack_from("<III", fsb, 4)
    if fsb[:4] != b"FSB5" or version != 1:
        raise ValueError("Not an FSB5 v1")
    at, out = 60, []
    for _ in range(count):
        mode = struct.unpack_from("<Q", fsb, at)[0]
        at += 8
        start, more = at, mode & 1
        while more:
            word = struct.unpack_from("<I", fsb, at)[0]
            more = word & 1
            at += 4 + ((word >> 1) & 0xffffff)
        out.append((mode >> 34, (1, 2, 6, 8)[(mode >> 5) & 3], (mode >> 1) & 0xf, fsb[start:at]))
    return out


def write_fsb5_pcm16(samples, seed):
    """FSB5 v1 bytes of [(int16 array frames x channels at 48 kHz, extra chunk bytes)] with codec PCM16 (2)."""
    headers, data = [], bytearray()
    for pcm, extra in samples:
        frames, channels = pcm.shape
        if channels not in (1, 2):
            raise ValueError("PCM16 FSB samples are mono or stereo")
        if len(data) % 32:
            data += bytes(32 - len(data) % 32)
        mode = (1 if extra else 0) | (9 << 1) | ((channels - 1) << 5) | ((len(data) >> 5) << 7) | (frames << 34)
        headers.append(struct.pack("<Q", mode) + extra)
        data += pcm.astype("<i2").tobytes()
    if len(data) % 32:
        data += bytes(32 - len(data) % 32)
    head = b"".join(headers)
    digest = uuid.uuid5(uuid.NAMESPACE_URL, "expanded-garage-fsb:" + seed).bytes
    return (b"FSB5" + struct.pack("<6I", 1, len(samples), len(head), 0, len(data), 2) + bytes(16) + digest
            + head + bytes(data))


def set_sample_bank(tree, fsb):
    """Bank bytes of the editable tree with its `SND ` holding fsb at a 32-byte aligned file offset and SNDH
    pointing at it (the layout FH4's PG banks use)."""
    def place(sndh, snd):
        def walk(items):
            out = []
            for item in items:
                if item[0] == b"LIST":
                    out.append((b"LIST", item[1], walk(item[2])))
                elif item[0] == b"SNDH":
                    out.append((b"SNDH", sndh))
                else:
                    out.append(item)
            return out
        body = [item for item in walk(tree) if item[0] != b"SND "]
        return write_bank(body + [(b"SND ", snd)])

    if not any(t == b"SNDH" for t, _, _ in leaf_chunks(chunks(write_bank(tree)))):
        raise ValueError("Bank has no SNDH chunk")
    probe = place(put_varint(3) + struct.pack("<HII", 8, 0, 0), fsb)
    offset = len(probe) - len(fsb) - (len(fsb) & 1)       # SND payload start
    pad = -offset % 32
    final = place(put_varint(3) + struct.pack("<HII", 8, offset + pad, len(fsb)), bytes(pad) + fsb)
    if final[offset + pad:offset + pad + 4] != b"FSB5":
        raise ValueError("FSB placement moved")
    return final
