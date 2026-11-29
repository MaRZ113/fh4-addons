"""Adapt named FM7 FSB5 engine recordings to the native FH4 granular packs."""

from collections import defaultdict
from hashlib import sha256
import os
from pathlib import Path
import re
import struct

import numpy as np

from . import fh4_audio

MAX_LEVEL_SLOPE = 4.0 / 500  # dB per rpm
PACK_PEAK = 0.74
XMA2_MIN_RPM_SPACING = 65


def balance_loop_levels(points):
    """Smooth adjacent RMS levels in RPM while retaining the track's overall dynamics."""
    rpm, signals = zip(*points)
    levels = 20 * np.log10([np.sqrt(np.mean(signal ** 2)) for signal in signals])
    lower, upper = levels.copy(), levels.copy()
    for indices in (range(1, len(rpm)), range(len(rpm) - 2, -1, -1)):
        for current in indices:
            previous = current - indices.step
            limit = MAX_LEVEL_SLOPE * abs(rpm[current] - rpm[previous])
            lower[current] = min(lower[current], lower[previous] + limit)
            upper[current] = max(upper[current], upper[previous] - limit)
    # Centre between the nearest slope-limited envelopes. One common gain
    # then leaves room for peaks without reintroducing a jump between loops.
    gains = 10 ** (((lower + upper) / 2 - levels) / 20)
    balanced = [signal * gain for signal, gain in zip(signals, gains, strict=True)]
    peak = max(np.abs(signal).max() for signal in balanced)
    return [(speed, signal * (PACK_PEAK / peak)) for speed, signal in zip(rpm, balanced, strict=True)]


def stream_names(bank, *, codec_id=16):
    """Read the embedded FMOD sample bank and its ordered sample-name table."""
    if bank[:4] != b"RIFF" or bank[8:12] != b"FEV ":
        raise ValueError("Expected an FMOD Studio event bank")
    start = bank.find(b"FSB5")
    if start < 0:
        raise ValueError("FM7 bank has no FSB5 samples")
    version, count, headers, strings, samples, codec = struct.unpack_from("<6I", bank, start + 4)
    base = start + 60 + headers
    end = base + strings + samples
    if version != 1 or codec != codec_id or not 0 < count <= strings // 4 or end > len(bank):
        raise ValueError("Unsupported FM7 FSB5 header")
    names = []
    for relative in struct.unpack_from(f"<{count}I", bank, base):
        if not count * 4 <= relative < strings:
            raise ValueError("Invalid FM7 FSB5 sample name offset")
        name_at = base + relative
        names.append(bank[name_at:bank.index(b"\0", name_at, base + strings)].decode("ascii"))
    return bank[start:end], names


def engine_samples(names, *, max_rpm=10500):
    """Prefer samples labelled for the event's own engine before its named donor sets."""
    groups = defaultdict(lambda: defaultdict(dict))
    for index, name in enumerate(names):
        direct = re.fullmatch(r"(Engine|Exhaust|Intake)_(\d{4,5})", name, re.I)
        shared = re.fullmatch(r"(.+)_(?:(ENG|EXH|INT)(?:_acc)?|(Engine|Exhaust|Intake)_acc)_(\d{4,5})",
                              name, re.I)
        if direct:
            group, kind, rpm = "", direct[1][:3], direct[2]
        elif shared:
            group, short, long, rpm = shared.groups()
            kind = short or long
        else:
            continue
        rpm = int(rpm)
        if 500 <= rpm <= max_rpm:
            groups[kind[:3].lower()][group].setdefault(rpm, index)
    result = {}
    for kind, tracks in groups.items():
        eligible = [(group, points) for group, points in tracks.items()
                    if len(points) >= 5 and max(points)-min(points) >= 2500]
        if eligible:
            _, points = min(eligible, key=lambda item: (bool(item[0]), -len(item[1]), item[0]))
            result[kind] = sorted(points.items())
    return result if {"eng", "exh", "int"} <= result.keys() else {}


ALTERNATE_CENTROID_RATIO = 1.45
ALTERNATE_WINDOW_RPM = 1000


def spectral_centroid(signal, rate=48000):
    power = np.abs(np.fft.rfft(signal)) ** 2
    return float((power * np.fft.rfftfreq(len(signal), 1 / rate)).sum() / max(power.sum(), 1e-12))


def main_recording_series(points):
    """Drop the interleaved second recording series of an FM6 role.

    FM6 banks name two sets alike (`Exhaust_NNNNN {guid}`): the Aztek exhaust holds the series on the engine
    grid (1025, 1553, 2065, 2607, 3098 ...; centroid 103-502 Hz) and a second one between them (1494, 2476,
    2981, 3413 ...; 311-904 Hz at the same rpm). Interleaved, the timbre switched every ~100 rpm: the uneven,
    choppy sound (owner). A point is from the second set when its centroid exceeds 1.45x the lower third of
    its neighbours within 1000 rpm. The idle point stays."""
    if os.environ.get("EXPANDED_GARAGE_FM6_SERIES") == "all" or len(points) < 8:
        return points, []
    logs = np.log([spectral_centroid(signal) for _, signal in points])
    rpm = np.array([r for r, _ in points])
    alternate = []
    for i in range(1, len(points)):
        near = [j for j in range(len(points)) if j != i and abs(rpm[j] - rpm[i]) <= ALTERNATE_WINDOW_RPM]
        if len(near) >= 3 and logs[i] - np.quantile(logs[near], 1 / 3) > np.log(ALTERNATE_CENTROID_RATIO):
            alternate.append(i)
    kept = [p for i, p in enumerate(points) if i not in alternate]
    if len(alternate) < 3 or len(kept) < 5 or kept[-1][0] - kept[0][0] < 2500:
        return points, []
    return kept, [int(rpm[i]) for i in alternate]


def xma2_loop_grid(points):
    """Remove crowded control points, preferring the recording with the cleaner seam."""
    def seam(signal):
        return abs(signal[-1] - signal[0]) / max(np.sqrt(np.mean(np.diff(signal) ** 2)), 1e-12)

    selected = [points[0]]  # idle
    for rpm, signal in points[1:-1]:
        previous, old = selected[-1]
        if rpm - previous >= XMA2_MIN_RPM_SPACING:
            selected.append((rpm, signal))
        elif len(selected) > 1 and seam(signal) < seam(old):
            selected[-1] = rpm, signal
    end = points[-1]
    if end[0] - selected[-1][0] < XMA2_MIN_RPM_SPACING:
        selected.pop()
    return [*selected, end]  # keep the high end of the source range


def compile_bank(bank_path, media, event, mix, *, codec_id=16, max_rpm=10500):
    """Use native FH4 event/mixer metadata and source RPM samples. Return None for unknown banks."""
    if not bank_path.is_file() or os.environ.get("EXPANDED_GARAGE_SOUND") == "off":
        return None
    decoder = Path(os.environ.get("EXPANDED_GARAGE_VGMSTREAM") or fh4_audio.VGMSTREAM)
    if not decoder.is_file():
        raise ValueError(f"vgmstream-cli required for FM7 audio: {decoder}")
    bank, names = stream_names(bank_path.read_bytes(), codec_id=codec_id)
    labels = [re.sub(r" \{[0-9a-f-]{36}\}$", "", n, flags=re.I) for n in names] if codec_id == 10 else names
    tracks = engine_samples(labels, max_rpm=max_rpm)
    if not tracks:
        return None
    native_bank, native_assets = mix
    # FM7 PC engine tracks in this bank family are FADPCM at 48 kHz. Get explicit
    # WAV rates from the decoder so the pack is also correct for other source rates.
    samples = fh4_audio.decode_bank_waves(bank, sorted({i for rows in tracks.values() for _, i in rows}), decoder)
    loops, omitted, second = {}, {}, {}
    for role, rows in tracks.items():
        points = []
        for rpm, index in rows:
            pcm, rate = samples[index]
            signal = fh4_audio.resample_loop(pcm - pcm.mean(), rate)
            peak = np.abs(signal).max()
            if not np.isfinite(peak) or peak < 0.001:
                raise ValueError(f"Silent or invalid FM7 audio recording: {names[index]}")
            points.append((rpm, signal))
        # Only roles with clearly more recordings than the sparsest role carry a second series.
        if codec_id == 10 and len(rows) >= min(len(r) for r in tracks.values()) + 3:
            points, second[role] = main_recording_series(points)
            points = xma2_loop_grid(points)
        loops[role] = balance_loop_levels(points)
        selected = {rpm for rpm, _ in points}
        omitted[role] = [rpm for rpm, _ in rows if rpm not in selected]
    roles = {"Eng": "eng", "Exh": "exh", "Int": "int", "InL": "eng", "InR": "int"}
    stem = f"EG_{media.name}"
    packs, files = {}, {}
    for emitter, role in roles.items():
        pack_name = f"{stem}_{emitter}"
        packs[emitter] = pack_name
        files[fh4_audio.PACK_FOLDER + pack_name + ".zip"] = fh4_audio.pack(
            emitter, stem, loops[role], max_rpm=max(10000, loops[role][-1][0] + 500) if codec_id == 10 else 10000,
            match_phase=codec_id == 10)
    details = {
        "granular_bank": native_bank, "granular_assets": native_assets,
        "source_fsb5_sha256": sha256(bank).hexdigest(), "packs": packs,
        "tracks": {role: [{"rpm": r, "subsong": i + 1, "sample": names[i], "rate_hz": samples[i][1]}
                          for r, i in rows] for role, rows in tracks.items()},
        "off_throttle": "filtered approximation from source RPM samples",
        "level_matching": {"max_db_per_500_rpm": MAX_LEVEL_SLOPE * 500, "peak": PACK_PEAK},
    }
    if codec_id == 10:
        details["source_codec"] = "XMA2"
        details["rpm_transitions"] = {"min_spacing_rpm": XMA2_MIN_RPM_SPACING, "omitted_rpm": omitted,
                                      "second_series_rpm": second, "sweep_phase_matching": True}
    return fh4_audio.mapping_entry(media.name, event, native_bank, native_assets, packs), files, details
