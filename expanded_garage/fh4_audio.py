"""The car's own FM4 engine sound on FH4's granular engine synth.

FH4 picks a car's engine sound in `media/audio/cars/CarEngineEventMapping.xml`:
`<Engine mediaName=… engineName=…>` names the native FMOD event set (shifts, turbo, limiter), and an optional
`<GranularEngine granularBank granularAssets rpmScalar>` names five sample packs
(`<Engine>`, `<Exhaust>`, `<Intake>`, `<InternalL>`, `<InternalR>`) = `audio/enginesynth/pc/<name>.zip`.
Converted cars were absent from the mapping and got the `fallback` engine (NUL_Car_00).

A pack (stock and the Revolusound community packs, which load from `media/stripped/mediaoverride/rc0/audio/
enginesynth/pc/` without zipmanifest entries): mono 48 kHz MS ADPCM WAVs (block 70 bytes, 128 samples), one per
recorded rpm, `Acc_…` for throttle, `Dec_…` off throttle, `Idle_Dec_<rpm>`; two configs `<Emitter>_Acc_<n>.txt`
and `_Dec_` (`Loop,<rpm>,<file>,<engine cycles in the loop>` after common synth settings, CRLF), and a sweep per
config (`<config stem>_Acc_Sweep_GS.dat_ADPCM.wav`).

FM4 (IR `audio` section): the stock engine tuning `<engine>_et.xml` names three harmonic tunings (EngineAmbient,
EngineIntake, Exhaust at upgrade L0); each `_ht.xml` lists loops (`wavebankindex`, `rpm_sample`, `volume`) in an
FSB4 bank of whole-sample XMA loops at 36 kHz. FM4 has no off-throttle recordings: Dec reuses the loops,
low-passed and quieter. Emitters: Eng <- EngineAmbient, Int <- EngineIntake, Exh <- Exhaust (left), InL <- Engine,
InR <- Intake. The FMOD event donor is the native granular car with the same cylinder count and aspiration,
nearest in power (`donor`). EXPANDED_GARAGE_SOUND=off ships no sound.
"""

import hashlib
import io
import json
import os
import re
import struct
import subprocess
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
MAPPING = "media/audio/cars/CarEngineEventMapping.xml"
PACK_FOLDER = "media/stripped/mediaoverride/rc0/audio/enginesynth/pc/"
VGMSTREAM = ROOT / "tools/ForzaStudioEVO_0.0.7/vgmstream/vgmstream-cli.exe"
RATE = 48000
BLOCK, BLOCK_SAMPLES = 70, 128
ADAPT = np.array([230, 230, 230, 230, 307, 409, 512, 614, 768, 614, 512, 409, 307, 230, 230, 230], np.int64)
COEFFICIENTS = ((256, 0), (512, -256), (0, 0), (192, 64), (240, 0), (460, -208), (392, -232))
# FM4 harmonic tuning -> FH4 emitters.
EMITTERS = (("Eng", "EngineAmbient"), ("Exh", "Exhaust"), ("Int", "EngineIntake"),
            ("InL", "EngineAmbient"), ("InR", "EngineIntake"))
MAPPING_TAGS = (("Engine", "Eng"), ("Exhaust", "Exh"), ("Intake", "Int"), ("InternalL", "InL"), ("InternalR", "InR"))
# Synth settings of the stock/community packs (identical in every sampled config).
SETTINGS = (("LoopRPMRate", "1000"), ("GranularRPMRate", "1500"), ("MaxXFadeRPMRange", "10000"),
            ("RPMBufferZone", "500"), ("RPMSmoothing", "10"), ("GranuleXFade", "0.05"))
TAIL = (("MaxRPM", "10000"), ("ControlValueFactor", "1"), ("LimiterBlendDuration", "200"),
        ("MinRPMForGearSample", "4000"), ("GranularHoldWalkHalfLength", "2"), ("GranularHoldExitThreshold", "4"),
        ("ThrottleVolume", "0,2.2,1,2.2"), ("GearShiftCompleteVolume", "0,1,1000,1"))
DEC_CUTOFF_HZ, DEC_GAIN = 3500.0, 0.7
SWEEP_CHUNK, SWEEP_FADE = 0.35, 0.04
PEAK = 0.89          # -1 dBFS
ZIP_TIME = (2026, 1, 1, 0, 0, 0)


# --- MS ADPCM ----------------------------------------------------------------------------------------------------

def adpcm_encode(pcm):
    """MS ADPCM blocks (70 bytes, 128 samples) for int16 `pcm` whose length is a multiple of 128."""
    x = np.asarray(pcm, np.int64).reshape(-1, BLOCK_SAMPLES)
    count = len(x)
    best_err = np.full(count, np.inf)
    best = [None] * count
    for index, (c1, c2) in enumerate(COEFFICIENTS):
        s1, s2 = x[:, 1].copy(), x[:, 0].copy()
        first = (s1 * c1 + s2 * c2) >> 8
        delta = np.maximum(16, np.abs(x[:, 2] - first) // 4)
        start_delta = delta.copy()
        nibbles = np.zeros((count, BLOCK_SAMPLES - 2), np.int64)
        error = np.zeros(count)
        for i in range(2, BLOCK_SAMPLES):
            predicted = (s1 * c1 + s2 * c2) >> 8
            residual = x[:, i] - predicted
            nib = np.clip(np.floor(residual / delta + 0.5), -8, 7).astype(np.int64)
            decoded = np.clip(predicted + nib * delta, -32768, 32767)
            error += (x[:, i] - decoded) ** 2
            s2, s1 = s1, decoded
            nibbles[:, i - 2] = nib & 15
            delta = np.maximum(16, (ADAPT[nib & 15] * delta) >> 8)
        better = error < best_err
        best_err = np.where(better, error, best_err)
        for k in np.nonzero(better)[0]:
            best[k] = (index, int(start_delta[k]), nibbles[k])
    out = bytearray()
    for k, (index, delta, nibbles) in enumerate(best):
        out += struct.pack("<Bhhh", index, delta, int(x[k, 1]), int(x[k, 0]))
        out += bytes(((nibbles[0::2] << 4) | nibbles[1::2]).astype(np.uint8))
    return bytes(out)


def adpcm_decode(data):
    """int16 samples of MS ADPCM blocks (the encoder's inverse; used by the tests)."""
    out = []
    for offset in range(0, len(data), BLOCK):
        index, delta, s1, s2 = struct.unpack_from("<Bhhh", data, offset)
        c1, c2 = COEFFICIENTS[index]
        samples = [s2, s1]
        for byte in data[offset + 7:offset + BLOCK]:
            for nib in (byte >> 4, byte & 15):
                signed = nib - 16 if nib & 8 else nib
                predicted = (s1 * c1 + s2 * c2) >> 8
                value = max(-32768, min(32767, predicted + signed * delta))
                samples.append(value)
                s2, s1 = s1, value
                delta = max(16, (int(ADAPT[nib]) * delta) >> 8)
        out.extend(samples)
    return np.asarray(out, np.int16)


def wav(pcm):
    """RIFF WAVE, MS ADPCM mono 48 kHz, fmt as the stock packs (cbSize 32, seven coefficient pairs)."""
    data = adpcm_encode(pcm)
    fmt = struct.pack("<HHIIHHHHH", 2, 1, RATE, RATE * BLOCK // BLOCK_SAMPLES, BLOCK, 4, 32, BLOCK_SAMPLES, 7)
    fmt += b"".join(struct.pack("<hh", a, b) for a, b in COEFFICIENTS)
    body = b"WAVE" + b"fmt " + struct.pack("<I", len(fmt)) + fmt + b"data" + struct.pack("<I", len(data)) + data
    return b"RIFF" + struct.pack("<I", len(body)) + body


# --- signal ------------------------------------------------------------------------------------------------------

def resample_loop(x, source_rate):
    """Periodic FFT resampling to 48 kHz; the length is rounded to whole ADPCM blocks so the loop stays seamless."""
    target = max(BLOCK_SAMPLES, int(round(len(x) * RATE / source_rate / BLOCK_SAMPLES)) * BLOCK_SAMPLES)
    spectrum = np.fft.rfft(x)
    out = np.zeros(target // 2 + 1, complex)
    keep = min(len(spectrum), len(out))
    out[:keep] = spectrum[:keep]
    return np.fft.irfft(out, target) * (target / len(x))


def lowpass_loop(x, cutoff):
    spectrum = np.fft.rfft(x)
    freq = np.fft.rfftfreq(len(x), 1 / RATE)
    spectrum *= 1 / (1 + (freq / cutoff) ** 4)
    return np.fft.irfft(spectrum, len(x))


def to_pcm(x):
    return np.clip(np.round(x * 32767), -32768, 32767).astype(np.int16)


def sweep(loops, descending, *, match_phase=False):
    """A continuous run through the loops in rpm order (ascending for Acc, descending for Dec)."""
    chunk, fade = int(SWEEP_CHUNK * RATE), int(SWEEP_FADE * RATE)
    order = sorted(loops, key=lambda item: item[0], reverse=descending)
    out = np.zeros(0)
    ramp = np.linspace(0, 1, fade)
    for _, x in order:
        if match_phase and len(out) >= fade:
            # Search a periodic window of the new recording. Linear fading
            # across opposite phases can mute a strong harmonic at the join.
            shifts = min(len(x), fade)
            window = np.resize(x, fade + shifts - 1)
            target = out[-fade:] * np.sin(np.pi * ramp) ** 2
            energies = np.convolve(window ** 2, np.ones(fade), mode="valid")
            scores = np.correlate(window, target, mode="valid") / np.sqrt(np.maximum(energies, 1e-12))
            x = np.roll(x, -int(scores.argmax()))
        piece = np.resize(x, chunk + fade)
        if len(out) < fade:
            out = piece
            continue
        out[-fade:] = out[-fade:] * (1 - ramp) + piece[:fade] * ramp
        out = np.concatenate([out, piece[fade:]])
    length = len(out) // BLOCK_SAMPLES * BLOCK_SAMPLES
    return out[:length]


# --- FM4 source ----------------------------------------------------------------------------------------------------

def _children(node, tag):
    return [c for c in node.get("children", ()) if c.get("tag") == tag]


def fm4_tunings(root, ir):
    """{FM4 emission: (bank bytes, [(rpm, wavebank index, volume)], subsongs)} from the IR audio records."""
    records = ir["sections"]["audio"]["data"]["records"]
    by_name = {r["name"].casefold(): r for r in records}
    et = next((r for r in records if r["name"].casefold().endswith("_et.xml")), None)
    if et is None:
        return {}
    out = {}
    for emission in ("EngineAmbient", "EngineIntake", "Exhaust"):
        nodes = _children(et["xml"], emission)
        upgrade = _children(nodes[0], "Upgrade") if nodes else []
        name = upgrade[0]["attributes"].get("L0", "") if upgrade else ""
        ht = by_name.get(name.casefold())
        if ht is None:
            continue
        bank = by_name.get(ht["xml"]["attributes"].get("name", "").casefold())
        if bank is None:
            continue
        group = next((g for g in ht["xml"]["children"] if _children(g, "Loop")), None)
        if group is None:
            continue
        loops = [(int(a["rpm_sample"]), int(a["wavebankindex"]), float(a.get("volume", 1)))
                 for a in (n["attributes"] for n in _children(group, "Loop"))]
        data = (root / "blobs" / bank["provenance"]["asset"]).read_bytes()
        out[emission] = (data, loops, {s["index"]: s for s in bank["subsongs"]})
    return out


def _curve_end(node):
    """y2 (full throttle / top of range) of the first ThreePointCurve under node, or None."""
    for child in node.get("children", ()):
        if child.get("tag") == "ThreePointCurve":
            return float(child["attributes"].get("y2", 0))
        found = _curve_end(child)
        if found is not None:
            return found
    return None


def emission_gains(ir):
    """{FM4 emission: mix gain relative to the loudest} from the engine tuning's HarmonicTunings EmissionGroup0-2
    (EngineAmbient, EngineIntake, Exhaust) Volume/Gain at full throttle. FM4/FH1 mix the three emissions at these
    levels; FH4 plays every pack at its own level, so a pack normalised to full scale needs this gain
    (FOR_GTX1_06 exhaust 0.35 against ambient 0.8: played at full scale it was harsh). Empty when absent or
    EXPANDED_GARAGE_EMISSION_GAINS=off."""
    if os.environ.get("EXPANDED_GARAGE_EMISSION_GAINS") == "off":
        return {}
    records = ir["sections"]["audio"]["data"]["records"]
    et = next((r for r in records if r["name"].casefold().endswith("_et.xml")), None)
    tunings = _children(et["xml"], "HarmonicTunings") if et else []
    if not tunings:
        return {}
    gains = {}
    for number, emission in enumerate(("EngineAmbient", "EngineIntake", "Exhaust")):
        group = _children(tunings[0], f"EmissionGroup{number}")
        volume = _children(group[0], "Volume") if group else []
        value = _curve_end(volume[0]) if volume else None
        if value is not None and value > 0:
            gains[emission] = value
    top = max(gains.values(), default=0)
    return {k: v / top for k, v in gains.items()} if top > 0 else {}


def decode_bank(data, indices, vgmstream):
    """{subsong index: float mono samples at the bank rate} through vgmstream-cli (XMA needs its FFmpeg build)."""
    return {index: frames for index, (frames, _) in decode_bank_waves(data, indices, vgmstream).items()}


def decode_bank_waves(data, indices, vgmstream):
    """Decode each selected subsong and return its mono samples and actual WAV rate."""
    import wave
    out = {}
    with tempfile.TemporaryDirectory(prefix="fm4-audio-") as tmp:
        bank = Path(tmp) / "bank.fsb"
        bank.write_bytes(data)
        for index in indices:
            target = Path(tmp) / f"{index}.wav"
            subprocess.run([str(vgmstream), "-i", "-s", str(index + 1), "-o", str(target), str(bank)],
                           check=True, capture_output=True)
            with wave.open(str(target)) as w:
                frames = np.frombuffer(w.readframes(w.getnframes()), np.int16).reshape(-1, w.getnchannels())
                rate = w.getframerate()
            out[index] = frames[:, 0].astype(np.float64) / 32768, rate
    return out


def emission_loops(data, loops, subsongs, vgmstream, gain=1.0):
    """[(rpm, float loop at 48 kHz)] with FM4's per-loop volume, normalised to PEAK times the emission's mix gain."""
    decoded = decode_bank(data, sorted({i for _, i, _ in loops if i in subsongs}), vgmstream)
    top = max(v for _, _, v in loops) or 1.0
    out = []
    for rpm, index, volume in sorted(loops):
        # Volume-0 loops are switched off in the source (FH1 FOR_GTX1_06 exhaust 2710/3280 rpm, intake first/last);
        # as silent FH4 granular loops they cut the sound out between audible neighbours (owner: torn above 3500).
        if index not in decoded or volume <= 0:
            continue
        rate = subsongs[index]["sample_rate_hz"]
        out.append((rpm, resample_loop(decoded[index], rate) * (volume / top)))
    peak = max((np.abs(x).max() for _, x in out), default=0) or 1.0
    return [(rpm, x * (PEAK * gain / peak)) for rpm, x in out]


# --- pack --------------------------------------------------------------------------------------------------------

def cycles(rpm, samples):
    """Engine cycles (two revolutions) in a loop: Revolusound Acu_Integra_Eng 3311 rpm, 2.608 s -> 72."""
    return max(1, int(round(rpm / 120 * samples / RATE)))


def config(emitter, throttle, rows, minimum, *, max_rpm=10000):
    lines = [("Emitter", emitter), ("ThrottleLevel", throttle), *SETTINGS, ("MinRPM", str(minimum)), *TAIL]
    text = [f"{k},{max_rpm if k == 'MaxRPM' else v}" for k, v in lines] + [f"Loop,{rpm},{name},{n}" for rpm, name, n in rows]
    return ("\r\n".join(text) + "\r\n").encode("ascii")


def pack(emitter, stem, loops, *, max_rpm=10000, match_phase=False):
    """Zip bytes of one emitter pack from [(rpm, float loop)] (rpm ascending, lowest = idle)."""
    files, acc_rows, dec_rows = {}, [], []
    idle_rpm = loops[0][0]
    dec_loops = []
    for number, (rpm, x) in enumerate(loops, 1):
        if number == 1:
            name = f"Idle_Dec_{rpm}_ADPCM.wav"
        else:
            name = f"Acc_{number - 1:02d}_Acc_{rpm}_ADPCM.wav"
            files[name] = wav(to_pcm(x))
            acc_rows.append((rpm, name, cycles(rpm, len(x))))
            name = f"Dec_{number - 1:02d}_Dec_{rpm}_ADPCM.wav"
        dec = lowpass_loop(x, DEC_CUTOFF_HZ) * DEC_GAIN
        dec_loops.append((rpm, dec))
        files[name] = wav(to_pcm(dec))
        dec_rows.append((rpm, name, cycles(rpm, len(x))))
    if not acc_rows:   # a single recording: it is the whole Acc set as well
        files[f"Acc_01_Acc_{idle_rpm}_ADPCM.wav"] = wav(to_pcm(loops[0][1]))
        acc_rows.append((idle_rpm, f"Acc_01_Acc_{idle_rpm}_ADPCM.wav", cycles(idle_rpm, len(loops[0][1]))))
    for throttle, rows, source, descending in (("Acc", acc_rows, loops[1:] or loops, False),
                                               ("Dec", dec_rows, dec_loops, True)):
        config_name = f"{emitter}_{throttle}_{stem}"
        files[config_name + ".txt"] = config(emitter, throttle, rows, idle_rpm, max_rpm=max_rpm)
        files[f"{config_name}_{throttle}_Sweep_GS.dat_ADPCM.wav"] = wav(
            to_pcm(sweep(source, descending, match_phase=match_phase)))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(files):
            info = zipfile.ZipInfo(name, ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, files[name])
    return out.getvalue()


# --- mapping -----------------------------------------------------------------------------------------------------

ENTRY = re.compile(r'<Engine mediaName="([^"]+)" engineName="([^"]+)"\s*>\s*<GranularEngine granularBank="([^"]+)"'
                   r' granularAssets="([^"]+)" rpmScalar="([^"]+)"')


AUDIO_GLOBALS = ROOT / "game/ForzaHorizon4/media/audio/AudioGlobals.xml"


def open_cars(path=AUDIO_GLOBALS):
    """engineNames of AudioGlobals.xml CarsWithNoWipers (racers, buggies, roadsters): never event donors for a
    road car (visual-45 picked the AC Class 10 buggy for the SX4)."""
    if not Path(path).is_file():
        return set()
    text = Path(path).read_text(encoding="utf-8-sig", errors="replace")
    block = re.search(r"<CarsWithNoWipers>(.*?)</CarsWithNoWipers>", text, re.S)
    return {n.casefold() for n in re.findall(r'EngineName="([^"]+)"', block.group(1))} if block else set()


ENGINE_EVENTS = Path(__file__).with_name("fh4-engine-events-v1.json")
# Stock forced induction that a native car event voices with a production / race turbo branch (List_Aspiration:
# 2 turbo, 3 twin turbo, 4 quad turbo, 7 turbo and supercharger); naturally aspirated and supercharged engines
# carry TURBO_Modified*, heard only with a turbo upgrade (fh4-extra-sound-groups-audit).
TURBO_ASPIRATION = {2, 3, 4, 7}


def engine_events(path=ENGINE_EVENTS):
    """{engineName casefold: {"turbo", "transmission", "bov"}} (research/extract_engine_events.py)."""
    if os.environ.get("EXPANDED_GARAGE_SOUND_BRANCHES") == "off" or not Path(path).is_file():
        return {}
    return {k.casefold(): v for k, v in json.loads(Path(path).read_text(encoding="utf-8"))["events"].items()}


def source_layout(ir):
    """(engine placement, race car) of the source: Data_Car EnginePlacementID 1 front, 2 mid, 3 rear;
    CarTypeID 2 (track editions: Challenge, GT3, R8 LMS) and 3 (race cars) take the Race gearbox branches."""
    record = ir["sections"]["physics"]["data"]["tables"]["Data_Car"][0]["record"]
    return record.get("EnginePlacementID"), record.get("CarTypeID") in (2, 3)


def branch_mismatch(event, aspiration_id, placement, race):
    """(turbo class, gearbox side, street/race) mismatches of a native engine event against the source car.
    Native events put the gearbox on the engine's side of the listener (Transmission_*_Front for front engines,
    _Rear for mid and rear: 36 of 40 cars with their own event)."""
    if event is None:
        return (1, 1, 1)
    turbo = not event["turbo"].startswith("TURBO_Modified")
    side = event["transmission"].endswith("_Front")
    return (turbo != (aspiration_id in TURBO_ASPIRATION),
            placement is not None and side != (placement == 1),
            race is not None and ("Race" in event["transmission"]) != race)


def donor(mapping_text, db, cylinders_id, aspiration_id, power, excluded=frozenset(), layout=None, events=None,
          own_sound=False):
    """(engineName, granularBank, granularAssets) of the native granular car whose engine matches best.

    The donor's event also brings its turbo, blow-off and gearbox branches. With `layout` ((placement, race) of
    the source) and `events` (engine_events) those branches are matched too: first when the car's own recordings
    replace the donor's engine sound (`own_sound`), after cylinders and aspiration otherwise."""
    rows = {m.casefold(): (c, a, p) for m, c, a, p in db.execute(
        "SELECT MediaName, CylinderID, AspirationID_Stock, EngineGraphingMaxPower FROM Data_Engine")}
    candidates = []
    for media, engine, bank, assets, _ in ENTRY.findall(mapping_text):
        c, a, p = rows.get(media.casefold(), (None, None, None))
        if c is None or engine.casefold() in excluded or media.casefold() in excluded:
            continue
        engine_match = (c != cylinders_id, a != aspiration_id)
        branches = (branch_mismatch(events.get(engine.casefold()), aspiration_id, *layout)
                    if events and layout else ())
        score = ((*branches, *engine_match) if own_sound else (*engine_match, *branches)) + (
            abs((p or 0) - (power or 0)), media)
        candidates.append((score, (engine, bank, assets)))
    if not candidates:
        raise ValueError("No native granular engine in CarEngineEventMapping.xml")
    return min(candidates)[1]


EV_SOUND = "RIM_Concept2_19"
# The native granular electric car on the Rimac event (RAE_Tachyon_19): its bank and assets carry an EV's own packs.
EV_GRANULAR = ("GS_RAE_Tachyon_19", "E_E0NM_American_Electric_02")
# FM4 (and the identical FH1) shared electric motor bank: two sets of four XMA loops at 3500/5500/9500/12500 rpm,
# `AC_TES_Signature_Prototype_<rpm>` (Tesla) and the generic `ElectircEngine_<rpm>_Down12_Wet`.
FM4_AUDIO = Path("F:/Forza_Folder/Forza Motorsport 4/Forza Motorsport 4 (USA) (Disc 1) (Play Disc)/Media/audio/cars")
ELECTRIC_BANK = "ElectricMotor/electricengine.fsb"
ELECTRIC_RPM = (3500, 5500, 9500, 12500)


def electric_bank():
    """Bytes of the FM4 shared electric motor bank (EXPANDED_GARAGE_FM4_AUDIO: its Media/audio/cars), or None."""
    if os.environ.get("EXPANDED_GARAGE_EV_SOUND") == "rimac":
        return None
    path = Path(os.environ.get("EXPANDED_GARAGE_FM4_AUDIO") or FM4_AUDIO) / ELECTRIC_BANK
    return path.read_bytes() if path.is_file() else None


def electric_loops(data, media, vgmstream):
    """[(rpm, float loop at 48 kHz)] of the FM4 motor set for this car: the Tesla signature set for TES_ cars, the
    generic set otherwise (the FEV picks per car; the recording names say which car the first set belongs to)."""
    import wave
    signature = re.sub(r"^EG_", "", media, flags=re.I).upper().startswith("TES_")
    rows = []
    with tempfile.TemporaryDirectory(prefix="fm4-ev-") as tmp:
        bank = Path(tmp) / "bank.fsb"
        bank.write_bytes(data)
        index = 0
        while True:
            index += 1
            target = Path(tmp) / f"{index}.wav"
            run = subprocess.run([str(vgmstream), "-i", "-s", str(index), "-o", str(target), str(bank)],
                                 capture_output=True, text=True, errors="replace")
            if run.returncode or not target.is_file():
                break
            name = re.search(r"stream name: (\S+)", run.stdout)
            match = re.search(r"(AC_TES_Signature_Prototype|ElectircEngine)_(\d+)", name.group(1) if name else "")
            if match and (match.group(1) == "AC_TES_Signature_Prototype") == signature:
                with wave.open(str(target)) as w:
                    frames = np.frombuffer(w.readframes(w.getnframes()), np.int16).reshape(-1, w.getnchannels())
                    rate = w.getframerate()
                # FSB4 names stop at 30 characters (AC_TES_Signature_Prototype_12 for _12500): the digits left are the
                # start of one of the bank's four rpm points.
                rpm = next((r for r in ELECTRIC_RPM if str(r).startswith(match.group(2))), None)
                if rpm is not None:
                    rows.append((rpm, resample_loop(frames[:, 0].astype(np.float64) / 32768, rate)))
            if index > 64:
                break
    rows.sort(key=lambda r: r[0])
    peak = max((np.abs(x).max() for _, x in rows), default=0) or 1.0
    return [(rpm, x * (PEAK / peak)) for rpm, x in rows]


def swap_engine_sources(ir):
    """Source EngineIDs of the car's own engine swaps in the compiler's order (fh4_db_compiler.engine_swaps)."""
    tables = ir["sections"]["physics"]["data"]["tables"]
    engines = tables.get("Data_Engine") or []
    stock = engines[0]["record"]["EngineID"] if engines else None
    rows = sorted((e["record"] for e in tables.get("List_UpgradeEngine", [])
                   if e["record"].get("Ordinal") == ir["vehicle"]["source_id"] and not e["record"]["IsStock"]
                   and e["record"]["EngineID"] != stock), key=lambda r: r["Id"])
    return [r["EngineID"] for r in rows]
CRLF = "\r\n"


def mapping_entry(media, engine, bank, assets, packs):
    lines = [f'    <Engine mediaName="{media}" engineName="{engine}">',
             f'        <GranularEngine granularBank="{bank}" granularAssets="{assets}" rpmScalar="1">']
    lines += [f"            <{tag}>{packs[emitter]}</{tag}>" for tag, emitter in MAPPING_TAGS]
    lines += ["        </GranularEngine>", "    </Engine>"]
    return "\r\n".join(lines) + "\r\n"


def patched_mapping(original, entries):
    """The stock mapping with the converted cars' entries before </Engines> (stock bytes otherwise kept)."""
    text = original.decode("utf-8-sig")
    bom = b"\xef\xbb\xbf" if original.startswith(b"\xef\xbb\xbf") else b""
    for media in re.findall(r'<Engine mediaName="([^"]+)"', "".join(entries)):
        if re.search(rf'<Engine mediaName="{re.escape(media)}"', text, re.I):
            raise ValueError(f"CarEngineEventMapping.xml already maps {media}")
    end = text.rindex("</Engines>")
    return bom + (text[:end] + "".join(entries) + text[end:]).encode("utf-8")


def compile_fleet(build, vehicles, baseline_db, compiled_db, mapping_path, vgmstream=None):
    """Write the sound packs and the patched mapping under `build`; return audio.json content (or None)."""
    if os.environ.get("EXPANDED_GARAGE_SOUND") == "off" or mapping_path is None:
        return None
    import sqlite3
    from . import fh4_cache
    from .vehicle_ir import sha256
    tool = Path(vgmstream or os.environ.get("EXPANDED_GARAGE_VGMSTREAM") or VGMSTREAM)
    if not tool.is_file():
        raise ValueError(f"vgmstream-cli is required for FM4 engine sound: {tool}")
    original = Path(mapping_path).read_bytes()
    mapping_text = original.decode("utf-8-sig")
    entries, files, cars = [], [], []
    excluded = open_cars(Path(os.environ.get("EXPANDED_GARAGE_AUDIO_GLOBALS") or AUDIO_GLOBALS))
    events = engine_events()
    # Swap engines that are another converted car's stock engine (FM4 AUD_8_TTR_04 V10 641 = AUD_2_R15TDI_09)
    # take that car's mapping, its own recordings included, when both are in this build.
    stock_engines = {}
    for vehicle in vehicles:
        engines = vehicle.ir["sections"]["physics"]["data"]["tables"].get("Data_Engine") or []
        if engines:
            stock_engines[vehicle.ir["vehicle"]["source_game"], engines[0]["record"]["EngineID"]] =                 vehicle.identity["media_name"]
    pending = []
    with closing(sqlite3.connect(f"file:{baseline_db}?mode=ro", uri=True)) as base, \
            closing(sqlite3.connect(f"file:{compiled_db}?mode=ro", uri=True)) as compiled:
        for vehicle in vehicles:
            media = vehicle.identity["media_name"]
            tunings = fm4_tunings(vehicle.root, vehicle.ir)
            engine_row = compiled.execute(
                "SELECT CylinderID, AspirationID_Stock, EngineGraphingMaxPower FROM Data_Engine WHERE MediaName=?",
                (media,)).fetchone()
            if engine_row is None:
                # Electric car: the native EVs borrow the Rimac's event (JAG_IPACE_18, VW_94_IDR_18 -> RIM_Concept2_19).
                # With the FM4 motor bank the car plays its own FM4 motor loops on that event as the native granular
                # EV RAE_Tachyon_19 does; EXPANDED_GARAGE_EV_SOUND=rimac keeps the Rimac's own sound.
                motor = electric_bank()
                loops = electric_loops(motor, media, tool) if motor else []
                if len(loops) < 2:
                    entries.append(f'    <Engine mediaName="{media}" engineName="{EV_SOUND}" />' + CRLF)
                    cars.append({"media_name": media, "engine_donor": EV_SOUND, "electric": True, "packs": {}})
                    continue
                stem = media if media.startswith("EG_") else f"EG_{media}"
                packs = {}
                for emitter, _ in EMITTERS:
                    name = f"{stem}_{emitter}"
                    relative = PACK_FOLDER + name + ".zip"
                    target = build / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(pack(emitter, stem, loops, max_rpm=max(10000, loops[-1][0] + 1500)))
                    files.append({"path": relative, "sha256": sha256(target)})
                    packs[emitter] = name
                entries.append(mapping_entry(media, EV_SOUND, *EV_GRANULAR, packs))
                cars.append({"media_name": media, "engine_donor": EV_SOUND, "electric": True, "packs": packs,
                             "granular_bank": EV_GRANULAR[0], "granular_assets": EV_GRANULAR[1],
                             "source_motor_bank": {"path": ELECTRIC_BANK, "sha256": hashlib.sha256(motor).hexdigest(),
                                                   "loops_rpm": [rpm for rpm, _ in loops]}})
                continue
            layout = source_layout(vehicle.ir)
            engine, bank, assets = donor(mapping_text, base, *engine_row, excluded=excluded, layout=layout,
                                         events=events, own_sound=bool(tunings))
            branches = events.get(engine.casefold())
            # Engine swaps (fh4_db_compiler.engine_swaps): each swap engine's own MediaName takes the native event
            # whose engine and branches match it best, with that donor's own sound (the swap has no recordings).
            swaps = []
            for swap_media, *swap_row in compiled.execute(
                    "SELECT MediaName, CylinderID, AspirationID_Stock, EngineGraphingMaxPower FROM Data_Engine "
                    "ORDER BY MediaName"):
                if not re.fullmatch(re.escape(media) + r"_E\d", swap_media or ""):
                    continue
                swap_engine = donor(mapping_text, base, *swap_row, excluded=excluded, layout=layout, events=events)[0]
                number = int(swap_media.rsplit("_E", 1)[1])
                sources = swap_engine_sources(vehicle.ir)
                record = {"media_name": swap_media, "engine_donor": swap_engine,
                          "donor_branches": events.get(swap_engine.casefold()),
                          "source_engine": sources[number - 1] if number <= len(sources) else None}
                pending.append((record, stock_engines.get((vehicle.ir["vehicle"]["source_game"],
                                                           record["source_engine"]))))
                swaps.append(record)
            if not tunings:
                # The source has no usable harmonic tuning. Use the donor's own sound.
                entries.append(f'    <Engine mediaName="{media}" engineName="{engine}" />' + CRLF)
                cars.append({"media_name": media, "engine_donor": engine, "donor_branches": branches,
                         "source_layout": layout, "engine_swaps": swaps, "granular_bank": bank,
                             "granular_assets": assets, "packs": {}, "source_tuning": None})
                continue
            packs = {}
            gains = emission_gains(vehicle.ir)
            for emitter, emission in EMITTERS:
                used = emission if emission in tunings else next(iter(tunings))
                stem = media if media.startswith("EG_") else f"EG_{media}"
                name = f"{stem}_{emitter}"
                data, loops, subsongs = tunings[used]
                gain = gains.get(used, 1.0)
                key = (data, loops, emitter, stem, tool.name) + ((gain,) if gain != 1.0 else ())
                payload = fh4_cache.cached_bytes(
                    "fm4-engine-pack", (__name__,), key,
                    lambda: pack(emitter, stem, emission_loops(data, loops, subsongs, tool, gain)))
                relative = PACK_FOLDER + name + ".zip"
                target = build / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(payload)
                files.append({"path": relative, "sha256": sha256(target)})
                packs[emitter] = name
            entries.append(mapping_entry(media, engine, bank, assets, packs))
            cars.append({"media_name": media, "engine_donor": engine, "donor_branches": branches,
                         "source_layout": layout, "engine_swaps": swaps, "granular_bank": bank,
                         "granular_assets": assets, "packs": packs})
    for record, owner in pending:
        own = next((e for e in entries if e.startswith(f'    <Engine mediaName="{owner}"')), None) if owner else None
        if own is not None:
            entries.append(own.replace(f'mediaName="{owner}"', f'mediaName="{record["media_name"]}"', 1))
            record["sound_from"] = owner
        else:
            entries.append(f'    <Engine mediaName="{record["media_name"]}" engineName="{record["engine_donor"]}" />'
                           + CRLF)
    if not entries:
        return None
    target = build / MAPPING
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(patched_mapping(original, entries))
    return {"mapping": {"path": MAPPING, "baseline_sha256": sha256(Path(mapping_path)), "sha256": sha256(target)},
            "packs": files, "cars": cars}


def verify(build, audio):
    """Hashes of the staged sound files and a readable pack layout."""
    from .vehicle_ir import sha256
    for item in [audio["mapping"], *audio["packs"]]:
        if sha256(build / item["path"]) != item["sha256"]:
            raise ValueError(f"Sound file changed: {item['path']}")
    for item in audio["packs"]:
        with zipfile.ZipFile(build / item["path"]) as archive:
            names = archive.namelist()
            configs = [n for n in names if n.endswith(".txt")]
            if len(configs) != 2 or sum("_Sweep_GS.dat_ADPCM.wav" in n for n in names) != 2:
                raise ValueError(f"Incomplete engine sound pack {item['path']}")
            for config_name in configs:
                for line in archive.read(config_name).decode("ascii").splitlines():
                    if line.startswith("Loop,") and line.split(",")[2] not in names:
                        raise ValueError(f"{item['path']}: {config_name} names a missing loop")


# --- ForzaVista --------------------------------------------------------------------------------------------------

CAR_EVENTS = "media/audio/cars/CarEventMapping.xml"
CAR_BLOCK = re.compile(r'[ \t]*<Car friendlyName="([^"]+)"[^>]*?(?:/>|>.*?</Car>)[^\S\r\n]*\r?\n', re.S)
ENGINE_NAME = re.compile(r'<Engine mediaName="([^"]+)" engineName="([^"]+)"')


def forzavista_entries(car_events, mapping, ordinals, replace=frozenset()):
    """(CarEventMapping.xml bytes, report) with a ForzaVista entry for every converted car of `ordinals`
    ({media: Data_Car Id}) that the engine mapping gives a native engine event.

    FH4 plays ForzaVista door, hood, trunk and starter sounds from the car's CarEventMapping entry (a template under
    /Master/Forzavista/ in GLB_Forzavista plus per-event overrides such as AV_STARTUP starters); converted cars had
    none and were silent there. The entry is the native car's whose event the car already plays (`engineName`):
    the same engine class brings a matching starter. Entries the file already holds stay unless named in `replace`.
    EXPANDED_GARAGE_FORZAVISTA_SOUND=off returns the input unchanged."""
    text = car_events.decode("utf-8-sig")
    bom = b"\xef\xbb\xbf" if car_events.startswith(b"\xef\xbb\xbf") else b""
    report = {"added": [], "kept": [], "no_donor": []}
    if os.environ.get("EXPANDED_GARAGE_FORZAVISTA_SOUND") == "off":
        return car_events, report
    blocks = {m.group(1).casefold(): m.group(0) for m in CAR_BLOCK.finditer(text)}
    engines = {media: engine for media, engine in ENGINE_NAME.findall(mapping)}
    by_engine = {}
    for media, engine in engines.items():
        if media.casefold() in blocks and not media.upper().startswith("EG_"):
            by_engine.setdefault(engine.casefold(), []).append(media)
    replace = {m.casefold() for m in replace}
    added = []
    for media, ordinal in sorted(ordinals.items()):
        key = media.casefold()
        if key in blocks and key not in replace:
            report["kept"].append(media)
            continue
        engine = engines.get(media, "")
        # The event's own car first (FER_F40_87 for engineName FER_F40_87), else the first car mapped to it.
        donors = ([engine] if engine.casefold() in blocks else []) + sorted(by_engine.get(engine.casefold(), []))
        if not donors:
            report["no_donor"].append(media)
            continue
        block = blocks[donors[0].casefold()]
        block = re.sub(r'friendlyName="[^"]+"', f'friendlyName="{media}"', block, count=1)
        block = re.sub(r'ordinal="[^"]+"', f'ordinal="{int(ordinal)}"', block, count=1)
        if key in blocks:
            text = text.replace(blocks[key], "", 1)
        added.append(block if block.endswith("\r\n") else block.rstrip("\n") + "\r\n")
        report["added"].append({"media_name": media, "ordinal": int(ordinal), "donor": donors[0]})
    if added:
        end = text.rindex("</CarEvents>")
        text = text[:end] + "".join(added) + text[end:]
    return bom + text.encode("utf-8"), report
