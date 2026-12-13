"""FMOD car bank pilot (installed as fmod-pilot-saab99-20261213 via refresh_overlay.py @pairs.txt): PG_EG_SAA_99Turbo_78.bank cloned from PG_MER_A45AMG_13 + strings + mapping entry, as a pairs file.
Builds from the live game files: once installed it stops with "already exists" (the strings bank has the paths)."""
import glob, hashlib, os, pickle, re, sys
from pathlib import Path

from expanded_garage import fmod_bank as fb

GAME = Path("C:/Forza_Research/game/ForzaHorizon4")
X = GAME / "media/audio/fmodopus/x64"
OUT = Path("F:/Forza_Folder/.scratch/fmod-pilot")
DONOR, NAME, MEDIA = "MER_A45AMG_13", "EG_SAA_99Turbo_78", "EG_SAA_99Turbo_78"
owners = {}
for _path in sorted(X.glob("*.bank")):
    _meta = fb.bank_meta(_path)
    if _meta[:4] == b"RIFF":
        for _id in fb.object_ids(fb.chunks(_meta, 12, len(_meta))):
            owners.setdefault(_id, set()).add(_path.stem)
shared = fb.kept_ids(owners, "PG_" + DONOR)
donor = (X / f"PG_{DONOR}.bank").read_bytes()
strings_raw = (X / "MasterBank.strings.bank").read_bytes()
version, stree = fb.read_bank(strings_raw)
stdt = next(p for t, _, p in fb.leaf_chunks(fb.chunks(strings_raw)) if t == b"STDT")
paths = fb.read_strings(stdt)
bank, new_paths, renames = fb.clone_car_bank(donor, DONOR, NAME, shared, paths)
print("renamed", len(renames), "new paths", new_paths.keys())
# checks: no old exclusive id left, no new id collides, references from global banks
assert not any(old in bank for old in renames), "old id left"
clone_ids = fb.object_ids(fb.chunks(bank))
assert not (set(clone_ids) & set(owners)) - shared, "collision"
assert set(clone_ids) & set(owners) == set(clone_ids) & shared
for g in glob.glob(str(X / "GLB_*.bank")) + [str(X / "MasterBank.bank")]:
    meta = fb.bank_meta(g)
    hits = [o for o in renames if o in meta]
    if hits: print("REFERENCED from", os.path.basename(g), len(hits))
merged = dict(paths); merged.update(new_paths)
new_stdt = fb.write_strings(merged)
assert fb.read_strings(new_stdt) == merged

def swap(tree):
    return [(b"LIST", i[1], swap(i[2])) if i[0] == b"LIST" else ((b"STDT", new_stdt) if i[0] == b"STDT" else i) for i in tree]
strings_new = fb.write_bank(swap(stree))
assert fb.write_bank(stree) == strings_raw
OUT.mkdir(parents=True, exist_ok=True)
(OUT / f"PG_{NAME}.bank").write_bytes(bank)
(OUT / "MasterBank.strings.bank").write_bytes(strings_new)
# mapping: only this car's engineName changes
mp = GAME / "media/audio/cars/CarEngineEventMapping.xml"
raw = mp.read_bytes()
old = f'<Engine mediaName="{MEDIA}" engineName="{DONOR}">'.encode()
assert raw.count(old) == 1
(OUT / "CarEngineEventMapping.xml").write_bytes(raw.replace(old, f'<Engine mediaName="{MEDIA}" engineName="{NAME}">'.encode()))
rel = {"media/audio/fmodopus/x64/" + f"PG_{NAME}.bank": OUT / f"PG_{NAME}.bank",
       "media/audio/fmodopus/x64/MasterBank.strings.bank": OUT / "MasterBank.strings.bank",
       "media/audio/cars/CarEngineEventMapping.xml": OUT / "CarEngineEventMapping.xml"}
(OUT / "pairs.txt").write_text("".join(f"{k}={v}\n" for k, v in rel.items()), encoding="utf-8")
print("sizes", len(donor), len(bank), len(strings_raw), len(strings_new))
