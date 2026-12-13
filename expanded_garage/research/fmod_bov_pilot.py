"""FMOD BOV pilot: PG_EG_SAA_99Turbo_78 with a local copy of its turbo module whose blow-off plays FM4 samples
per turbo upgrade level.

FM4 <car>_ET.xml names a blow-off set per upgrade slot n (blowoffL<n>Level = FM4 group L1-L3, blowoffL<n>Choice =
variant; 246 FM4 cars). FH4's turbo module places its blow-off instrument on the TurboUpgradeLevel condition
sheet (0.8-3.0); it becomes one instrument per run of slots with the same set: slot 1 0.8-1.5, 2 1.5-2.5, 3 2.5-3.0,
each playing its own copy of the blow-off event.

Clone of PG_MER_A45AMG_13 (as fmod_car_bank_pilot.py) + the closure of the A45's turbo module
(`TURBO_ProductionStreet`) and of its blow-off event (`BOV_4T3_LancerEvo8_A`) from GLB_CarSource, renamed. The
gear-dependent spool (`..._AIR...`) events stay global. The blow-off timeline has two multi-instruments behind
markers `Low` (Boost 0.25-0.6) and `High` (Boost 0.6-1); FM4 has `L<n>_BlowOff_<choice>_Lo/Hi` per turbo level,
the car's choice in <car>_ET.xml (blowoffL1Choice). Low <- FM4 BlowOff_L1_<c>_MED_*, High <- BlowOff_L1_<c>_HI_*,
each scaled to the peak of the FH4 sample it replaces. Samples are PCM16 48 kHz in the bank's own FSB5.

Reads the pristine strings bank from the earlier pilot's overlay preimage when the live one already has the paths.
"""
import json
import os
import struct
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

import numpy as np
from scipy.signal import resample_poly

from expanded_garage import fmod_bank as fb

GAME = Path("C:/Forza_Research/game/ForzaHorizon4")
X = GAME / "media/audio/fmodopus/x64"
VGM = Path("C:/Forza_Research/tools/ForzaStudioEVO_0.0.7/vgmstream/vgmstream-cli.exe")
FM4 = Path("F:/Forza_Folder/Forza Motorsport 4/Forza Motorsport 4 (USA) (Disc 1) (Play Disc)/Media/audio/cars")
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else "F:/Forza_Folder/.scratch/fmod-pilot/bov")
DONOR, NAME, MEDIA = "MER_A45AMG_13", "EG_SAA_99Turbo_78", "EG_SAA_99Turbo_78"
ET = "C:/Forza_Research/.scratch/waves/fm4/SAA_99Turbo_78/ir/vehicle.json"
TURBO = "event:/_Source/Forced Induction/Turbo Modules/FM7_Turbos/TURBO_ProductionStreet/TURBO_ProductionStreet"
BOV = "event:/_Source/Forced Induction/BOV Modules/Tuned Air Chuff/BOV_4T3_LancerEvo8_A"
PRE = Path("C:/Forza_Research/.scratch/fm7-to-fh4/fmod-pilot-saab99-20261213")


def decode(path, index):
    """int16 frames x channels and rate of subsong index (0-based) of an FSB/bank file."""
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "x.wav"
        subprocess.run([str(VGM), "-i", "-s", str(index + 1), "-o", str(target), str(path)], check=True,
                       capture_output=True)
        with wave.open(str(target)) as w:
            return (np.frombuffer(w.readframes(w.getnframes()), np.int16).reshape(-1, w.getnchannels()).copy(),
                    w.getframerate())


def to48k(pcm, rate):
    if rate == 48000:
        return pcm
    from math import gcd
    g = gcd(48000, rate)
    x = resample_poly(pcm.astype(np.float64), 48000 // g, rate // g, axis=0)
    return np.clip(np.round(x), -32768, 32767).astype(np.int16)


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    strings_path = X / "MasterBank.strings.bank"
    strings_raw = strings_path.read_bytes()
    owners = {}
    for path in sorted(X.glob("*.bank")):
        if path.stem == f"PG_{NAME}":
            continue                                    # the earlier pilot's own bank
        meta = fb.bank_meta(path)
        if meta[:4] == b"RIFF":
            for i in fb.object_ids(fb.chunks(meta, 12, len(meta))):
                owners.setdefault(i, set()).add(path.stem)
    _, stree = fb.read_bank(strings_raw)
    paths = fb.read_strings(next(p for t, _, p in fb.leaf_chunks(fb.chunks(strings_raw)) if t == b"STDT"))
    mine = {p: g for p, g in paths.items() if NAME in p}
    base = {p: g for p, g in paths.items() if NAME not in p}   # pilot 1 paths are recreated identically below
    donor = (X / f"PG_{DONOR}.bank").read_bytes()
    clone, new_paths, renames = fb.clone_car_bank(donor, DONOR, NAME, fb.kept_ids(owners, "PG_" + DONOR), base)
    if mine and mine != new_paths:
        raise SystemExit(f"Live strings carry other {NAME} paths: {sorted(mine)}")
    _, tree = fb.read_bank(clone)

    glb_meta = fb.bank_meta(X / "GLB_CarSource.bank")
    glb = fb.editable(fb.chunks(glb_meta, 12, len(glb_meta)))
    top, owner = fb.top_objects(glb)

    def kind(i):
        return top[i][0][0] if i in top else None
    turbo, bov = paths[TURBO], paths[BOV]
    events = {h for h in fb.closure(top, owner, [turbo]) if kind(h) == b"EVTS"}
    keep = events - {turbo, bov}
    tree, copy_renames, copied = fb.copy_objects(glb, tree, [turbo], NAME, keep=keep)
    if turbo not in copy_renames or bov not in copy_renames:
        raise SystemExit("Turbo or blow-off event not copied")

    # Blow-off timeline: multi-instruments by position; markers Low / High in that order.
    tl = next(h for h in fb.closure(top, owner, [bov], keep=events - {bov}) if kind(h) == b"TLNS")
    tl_bytes = b"".join(fb._leaf_bytes(x) for _, x in top[tl])
    if not (b"\x03\x00Low" in tl_bytes and b"\x04\x00High" in tl_bytes):
        raise SystemExit("Blow-off timeline has no Low/High markers")
    muits = sorted((struct.unpack_from("<I", tl_bytes, at + 16)[0], tl_bytes[at:at + 16])
                   for at in range(len(tl_bytes) - 15) if owner.get(tl_bytes[at:at + 16]) in top
                   and kind(owner[tl_bytes[at:at + 16]]) == b"MUIS")
    if len(muits) != 2:
        raise SystemExit(f"Blow-off timeline has {len(muits)} multi-instruments")

    def waves_of(muit):
        data = b"".join(fb._leaf_bytes(x) for _, x in top[muit])
        waits = [data[at:at + 16] for at in range(16, len(data) - 15) if kind(data[at:at + 16]) == b"WAIS"]
        out = []
        for w in waits:
            d = b"".join(fb._leaf_bytes(x) for _, x in top[w])
            out += [d[at:at + 16] for at in range(16, len(d) - 15) if kind(d[at:at + 16]) == b"WAVS"]
        return out
    low, high = (waves_of(m) for _, m in muits)

    # FM4 sets per upgrade slot
    ir = json.load(open(ET, encoding="utf-8"))
    et = next(r for r in ir["sections"]["audio"]["data"]["records"] if r["name"].endswith("_et.xml"))
    settings = next(c for c in et["xml"]["children"] if c["tag"] == "EngineSettings")["attributes"]
    slots = [(int(settings[f"blowoffL{n}Level"]), int(settings[f"blowoffL{n}Choice"])) for n in (1, 2, 3)]
    if os.environ.get("BOV_SLOTS"):                     # diagnostic override, e.g. 1_2,1_1,3_5
        slots = [tuple(int(v) for v in s.split("_")) for s in os.environ["BOV_SLOTS"].split(",")]
    print("blow-off slots", slots)
    sys.path.insert(0, "C:/Forza_Research/tools/driversf-forza-master/src")
    from dsfforza.formats.forza_audio import parse_fsb
    fm4_fsb = FM4 / "Turbos/turbos.fsb"
    subs = {s.name: s.index for s in parse_fsb(fm4_fsb.read_bytes()).subsongs}
    names = {i: n for n, i in subs.items()}

    def fm4_set(level, choice):
        lo = [i for n, i in sorted(subs.items()) if n.startswith(f"BlowOff_L{level}_{choice}_MED")]
        hi = [i for n, i in sorted(subs.items()) if n.startswith(f"BlowOff_L{level}_{choice}_HI")]
        if not lo or not hi:
            raise SystemExit(f"FM4 has no blow-off L{level}_{choice}")
        return lo, hi

    runs = []                                            # [(set, first slot, last slot)]
    for n, slot in enumerate(slots):
        if runs and runs[-1][0] == slot:
            runs[-1][2] = n
        else:
            runs.append([slot, n, n])
    LEVEL_RANGE = [(0.8, 1.5), (1.5, 2.5), (2.5, 3.0)]   # FH4 TurboUpgradeLevel per FM4 slot (native start 0.8)

    # one blow-off event copy per run: the first is the turbo module's own copy
    copies = [(copy_renames[bov], copy_renames)]
    for k, (slot, _, _) in enumerate(runs[1:], 1):
        tree, r, c = fb.copy_objects(glb, tree, [bov], f"{NAME}:bov{k}:L{slot[0]}_{slot[1]}", keep=events - {bov})
        copies.append((r[bov], r))
        copied.update(c)

    # instruments: clone the module's blow-off EVIT for each further run
    dtop, _ = fb.top_objects(tree)
    evit0 = next(h for h, v in dtop.items() if v[0][0] == b"EVIS" and v[0][1][2][0][1][16:32] == copies[0][0])
    evits = [evit0]
    new_items = []
    for k in range(1, len(runs)):
        item = dtop[evit0][0][1]
        ren = {i: fb.new_guid(f"{NAME}:evit{k}:{i.hex()}") for i in fb._item_ids(item)}
        item = fb._rename_item(item, ren)
        evib = item[2][0][1]
        item = (b"LIST", item[1], [(b"EVIB", evib[:16] + copies[k][0] + evib[32:])] + item[2][1:])
        new_items.append((b"EVIS", item))
        evits.append(evib[:16])
    tree = fb.insert_objects(tree, new_items)

    # condition sheets of the module copy
    module = copy_renames[turbo]
    level_parm = next(h for h, v in top.items() if v[0][0] == b"PRMS" and b"TurboUpgradeLevel" in fb._leaf_bytes(v[0][1]))

    def sheets(items):
        out = []
        for item in items:
            if item[0] == b"LIST" and item[1] == b"PMLO" and item[2][0][0] == b"PMLB" and item[2][0][1][32:48] == module:
                p = item[2][0][1]
                count, at = fb.varint(p, 48)
                if count < 3:                            # empty sheet: no width word
                    out.append(item)
                    continue
                width = struct.unpack_from("<H", p, at)[0]
                at += 2
                rows = [p[at + width * i:at + width * (i + 1)] for i in range(count >> 1)]
                tail = p[at + width * (count >> 1):]
                mine = [r for r in rows if r[:16] == evit0]
                if mine:
                    rows = [r for r in rows if r[:16] != evit0]
                    if p[16:32] == level_parm:
                        for k, (_, first, last) in enumerate(runs):
                            lo, hi = LEVEL_RANGE[first][0], LEVEL_RANGE[last][1]
                            rows.append(evits[k] + struct.pack("<ff", lo, hi - lo) + mine[0][24:])
                    else:
                        rows += [e + mine[0][16:] for e in evits]
                    p = p[:48] + fb.put_varint(2 * len(rows) + 1) + struct.pack("<H", width) + b"".join(rows) + tail
                item = (b"LIST", b"PMLO", [(b"PMLB", p)] + item[2][1:])
            elif item[0] == b"LIST":
                item = (b"LIST", item[1], sheets(item[2]))
            out.append(item)
        return out
    tree = sheets(tree)

    # Samples: the clone's own first (same indices), then every copied WAV.
    sndh = next(p for t, _, p in fb.leaf_chunks(fb.chunks(clone)) if t == b"SNDH")
    _, at = fb.varint(sndh, 0)
    off, size = struct.unpack_from("<II", sndh, at + 2)
    donor_fsb = clone[off:off + size]
    (OUT / "donor.fsb").write_bytes(donor_fsb)
    samples = []
    for i, (frames, channels, rate_index, extra) in enumerate(fb.fsb5_samples(donor_fsb)):
        pcm, rate = decode(OUT / "donor.fsb", i)
        if rate != 48000 or pcm.shape != (frames, channels):
            raise SystemExit(f"Donor sample {i} decoded as {pcm.shape} at {rate}")
        samples.append((pcm, extra))
    glb_bank = X / "GLB_CarSource.bank"
    plan, report, made = {}, [], {}
    jobs = [(old, copy_renames[old], None) for old in sorted(i for i in copy_renames if kind(i) == b"WAVS")
            if old not in low and old not in high]
    for k, (slot, _, _) in enumerate(runs):
        jobs += [(old, copies[k][1][old], slot) for old in low + high]
    for old_wav, new_wav, slot in jobs:
        payload = top[old_wav][0][1][1]
        fsb_index, sub = struct.unpack_from("<HI", payload, 20)
        original, rate = decode(glb_bank, sub)
        peak = max(1, int(np.abs(original).max()))
        if slot is not None:
            lo, hi = fm4_set(*slot)
            group, own = (lo, low) if old_wav in low else (hi, high)
            index = group[own.index(old_wav) % len(group)]
            key = (index, peak)
            if key not in made:
                fm4, fm4_rate = decode(fm4_fsb, index)
                pcm = to48k(fm4[:, :1], fm4_rate).astype(np.float64)
                pcm = np.clip(np.round(pcm * peak / max(1.0, np.abs(pcm).max())), -32768, 32767).astype(np.int16)
                made[key] = len(samples)
                samples.append((pcm, b""))
            source = f"FM4 {names[index]}"
        else:
            key = ("glb", sub)
            if key not in made:
                made[key] = len(samples)
                samples.append((to48k(original, rate), b""))
            source = f"GLB_CarSource #{sub}"
        plan[new_wav] = made[key]
        report.append((slot, "low" if old_wav in low else "high" if old_wav in high else "-", source, made[key]))

    def patch(items):
        out = []
        for item in items:
            if item[0] == b"LIST":
                out.append((b"LIST", item[1], patch(item[2])))
            elif item[0] == b"WAV " and item[1][:16] in plan:
                p = item[1]
                out.append((b"WAV ", p[:20] + struct.pack("<HI", 0, plan[p[:16]]) + p[26:]))
            else:
                out.append(item)
        return out
    tree = patch(tree)
    fsb = fb.write_fsb5_pcm16(samples, NAME)
    bank = fb.set_sample_bank([i for i in tree if i[0] != b"SND "], fsb)

    # checks
    ids = fb.object_ids(fb.chunks(bank))
    old_left = [i for _, r in copies for i in r if i in bank[:bank.index(b"SND ")]]
    new_ids = set(copy_renames.values()) | set(renames.values()) | {v for _, r in copies[1:] for v in r.values()}
    collide = [i for i in new_ids if i in owners]
    from collections import Counter
    expected = Counter(fb.object_ids(fb.chunks(clone)))
    wrapped = fb.write_chunks([(b"LIST", k, [(b"LCNT", struct.pack("<I", 1)), item]) for k, item in [x for v in copied.values() for x in v] + new_items])
    expected.update(fb.object_ids(fb.chunks(wrapped, 0)))
    got = Counter(ids)
    if old_left or collide or got != expected:
        diff = [(i.hex(), got[i], expected[i]) for i in set(got) | set(expected) if got[i] != expected[i]]
        for i, g, e in diff:
            raw = bytes.fromhex(i)
            print(i, "in copied as head:", [k for v in copied.values() for k, it in v if fb._item_ids(it)[:1] == [raw]],
                  "in clone:", raw in clone, "in glb top:", raw in top, "renamed-from:", [o.hex() for o, n in copy_renames.items() if n == raw])
        raise SystemExit(f"check failed: left {len(old_left)} collide {len(collide)} ids {diff[:6]}")
    print("slots", slots, "runs", runs)
    print("samples", len(samples), "fsb", len(fsb), "bank", len(bank), "copied", len(copied), "kept events", len(keep))
    for r in report:
        print("  ", r)

    merged = dict(base)
    merged.update(new_paths)
    new_stdt = fb.write_strings(merged)

    def swap(items):
        return [(b"LIST", i[1], swap(i[2])) if i[0] == b"LIST" else ((b"STDT", new_stdt) if i[0] == b"STDT" else i)
                for i in items]
    strings_new = fb.write_bank(swap(stree))
    (OUT / f"PG_{NAME}.bank").write_bytes(bank)
    (OUT / "MasterBank.strings.bank").write_bytes(strings_new)
    rel = {f"media/audio/fmodopus/x64/PG_{NAME}.bank": OUT / f"PG_{NAME}.bank",
           "media/audio/fmodopus/x64/MasterBank.strings.bank": OUT / "MasterBank.strings.bank"}
    (OUT / "pairs.txt").write_text("".join(f"{k}={v}\n" for k, v in rel.items()), encoding="utf-8")
    print("strings same as live:", strings_new == strings_raw)


if __name__ == "__main__":
    main()
