"""Manufacturer colours: ManufacturerColors.bin and Combo_Colors from the source paint list.

The FH4 "Manufacturer colors" tab reads the car archive's ManufacturerColors.bin
(a Grub 1.1 bundle with one MNCL 1.1 blob). Each record carries the swatch
colour as sRGB/255 floats and a shared library paint material. FM4 stores the
stock colours as Combo_Colors rows (RGB, Metallic). Each one is matched to the
nearest native paint material of the same finish from the palette collected
over all native archives (fh4-paint-palette-v1.json).
"""

from functools import lru_cache
from importlib.resources import files
import json
import os
import struct

from .fh4_model import Chunk, bundle

LIBRARY_PREFIX = "Game:\\Media\\cars\\_library\\materials\\"


@lru_cache(maxsize=1)
def palette():
    record = json.loads(files(__package__).joinpath("fh4-paint-palette-v1.json").read_text(encoding="utf-8"))
    return record["materials"]


def finish(member):
    name = member.rsplit("/", 1)[-1]
    if "_met" in name or "metallic" in name or "pearl" in name or "mica" in name:
        return "metallic"
    if "_solid" in name or "solid" in name:
        return "solid"
    return None


PAINT_FOLDERS = ("carcolors/", "carcolors_pbc/")
# Untinted chrome presets have no PAINT_COLOR. Their palette RGB can be the
# other tone of a car (chromesatin and chrometrim both claim 188/1/18).
# ChromeOrangeMet and ChromeSilverMet are real pigmented paints.
NOT_PAINT = ("carbon", "liver", "matt", "chromesatin.", "chrometrim.", "chromemirror.")


def paint(member):
    """A plain paint of the colour folders (carcolors/ also holds carbon fibre and livery materials)."""
    return member.startswith(PAINT_FOLDERS) and not any(word in member.rsplit("/", 1)[-1] for word in NOT_PAINT)


@lru_cache(maxsize=1)
def paint_map():
    """fm4-fh4-paint-map-v1.json (research/extract_paint_map.py): FM4 colour -> FH4 materials of the same paint
    on the 195 cars present in both games, and the colour calibration for unseen colours."""
    return json.loads(files(__package__).joinpath("fm4-fh4-paint-map-v1.json").read_text(encoding="utf-8"))


def calibrated(rgb):
    """FM4 swatch RGB as the matching FH4 swatch would be (FM4 stores saturated paints brighter: Ferrari giallo
    modena 254,215,50 in FM4 is 217,183,0 in FH4; fit fh4 = 255 * k * (fm4/255) ** g over 1,120 pairs)."""
    fit = paint_map()["calibration"]
    return tuple(255 * fit["scale"] * (c / 255) ** fit["gamma"] for c in rgb)


LIBRARY = None          # Materials.zip path (fh4.make_models), for the paints' own colours
PAINT_COLOR = 0xc0cb2820  # carcolors base colour, float4 linear


@lru_cache(maxsize=None)
def material_rgb(member):
    """sRGB 0..255 of a library paint's base colour, or None."""
    if LIBRARY is None:
        return None
    from .fh4 import library_mtpr
    from . import fh4_mtpr
    try:
        block, version = library_mtpr(LIBRARY, member)
        records, _ = fh4_mtpr.parse(block, version)
    except Exception:
        return None
    for name, kind, _, raw in records:
        if kind == 1 and name == PAINT_COLOR:
            return tuple(255 * min(max(c, 0.0), 1.0) ** (1 / 2.2) for c in struct.unpack_from("<3f", raw, len(raw) - 16))
    return None


def _hue_sat(rgb):
    import colorsys
    h, _, v = colorsys.rgb_to_hsv(*(c / 255 for c in rgb))
    lo, hi = min(rgb), max(rgb)
    return h * 360, (hi - lo) / hi if hi > 0 else 0.0


def consistent(member, entry):
    """The palette swatch and the material's own base colour agree: palette swatches come from native colour
    records, some of a car's other tone (carcolors/silvermiuratrim: swatch 188,204,66 green, the paint grey;
    the FM4 POR_CaymanR_12 peridot green became silver, owner). Metallic bases are darker than their swatch,
    so only saturation and hue are compared. EXPANDED_GARAGE_PAINT_CHECK=off: palette only."""
    import os
    # carcolors_pbc metallics take their look from flake/pearl layers, not the base colour: only plain carcolors/.
    own = material_rgb(member) if member.startswith("carcolors/") else None
    if own is None or os.environ.get("EXPANDED_GARAGE_PAINT_CHECK") == "off":
        return True
    (h1, s1), (h2, s2) = _hue_sat(entry["rgb"]), _hue_sat(own)
    if abs(s1 - s2) > 0.35:
        return False
    if s1 > 0.3 and s2 > 0.3 and min(abs(h1 - h2), 360 - abs(h1 - h2)) > 40:
        return False
    return True


def nearest_material(rgb, metallic, available, matte=False):
    """The FH4 material native cars use for this FM4 colour; otherwise the closest paint (calibrated colour) in
    the paint folders, never one of the opposite finish first.

    visual-52 matched the raw FM4 RGB against the whole palette and required a "_solid" name for solid paints:
    the Integra's Phoenix yellow (FM4 ffe200) became Koenigsegg yolk yellow and then a brighter "yellow",
    while FH4's own ACU_IntegraR_01 uses carcolors/ctr2yellow (owner: paints too bright); liveries and carbon
    fibre were candidates too. EXPANDED_GARAGE_PAINT_MATCH=raw: the visual-52 raw-RGB nearest match."""
    import os
    raw = os.environ.get("EXPANDED_GARAGE_PAINT_MATCH") == "raw"
    known = paint_map()["colors"].get("%02x%02x%02x" % tuple(rgb), {}) if not raw else {}
    for member, _ in sorted(known.items(), key=lambda item: (-item[1], item[0])) if not matte else ():
        if member in available and member in palette() and paint(member) and consistent(member, palette()[member]):
            return member
    target = rgb if raw else calibrated(rgb)
    opposite = "solid" if metallic else "metallic"
    candidates = [(m, e) for m, e in palette().items() if m in available
                  and (raw or (paint(m) and consistent(m, e)))]
    if matte:
        # Matte source paints (matte_colors) among the library's matte paints, which paint() leaves out.
        candidates = [(m, e) for m, e in palette().items() if m in available and matte_paint(m)
                      and consistent(m, e)] or candidates
    if not candidates:
        raise ValueError("No native paint material from the palette exists in the shared library")
    # Only the opposite finish is pushed back: most carcolors/ names carry no finish word.
    ranked = sorted(candidates, key=lambda item: (finish(item[0]) == opposite,
                                                  sum((a - b) ** 2 for a, b in zip(item[1]["rgb"], target)),
                                                  -item[1]["cars"], item[0]))
    return ranked[0][0]


METALLIC_PAINT_SCALE = 0.5   # FM4 Media/Cars/Shared.zip and FH1 Shared.zip ShaderSettings/Metallic.xml body


def scaled_rgb(rgb, scale):
    """sRGB 0..255 times `scale` in linear light (FM4 body PaintScale multiplies the paint colour)."""
    return tuple(int(round(255 * min(1.0, (c / 255) ** 2.2 * scale) ** (1 / 2.2))) for c in rgb)


FINISH_FIELDS = ("PaintScale", "SpecularAmount2", "SpecularAmount3")
# Shared ShaderSettings body defaults (FM4 Media/Cars/Shared.zip, FH1 Shared.zip): Normal.xml, Metallic.xml.
FINISH_DEFAULTS = {False: {"PaintScale": 1.0, "SpecularAmount2": 0.0, "SpecularAmount3": 0.0},
                   True: {"PaintScale": METALLIC_PAINT_SCALE, "SpecularAmount2": 7.0, "SpecularAmount3": 6.0}}
FLAKE_AMOUNT = 0x86EF8FB1
LOCAL_FOLDER = "materials/carcolors"


def finish_settings(read):
    """{Sequence: {field: value}} of the FINISH_FIELDS in ColorShaderSettings<N>.xml <body>."""
    import re
    out = {}
    for sequence in range(1, 256):
        raw = read(f"/colorshadersettings{sequence}.xml")
        if raw is None:
            continue
        body = re.search(r"<body>(.*?)</body>", raw.decode("utf-8-sig", "replace"), re.S | re.I)
        fields = {}
        for field in FINISH_FIELDS:
            value = body and re.search(rf'<{field}\s+value\s*=\s*"([^"]+)"', body.group(1), re.I)
            if value:
                fields[field] = float(value.group(1))
        if fields:
            out[sequence] = fields
    return out


def relative_finish(row):
    """(brightness, highlight) of a colour relative to a plain paint of its finish. Brightness: PaintScale over the
    default (Gallardo Giallo Fly 0.8 / 0.5 = 1.6). Highlight: the metallic specular lobes SpecularAmount2 + 3 over
    the default 7 + 6 (Gallardo Imperial Blue 2 + 6 = 0.62); solid paints have no lobes to compare."""
    metallic = bool(row["Metallic"])
    default = FINISH_DEFAULTS[metallic]
    finish = row.get("Finish") or ({"PaintScale": row["PaintScale"]} if "PaintScale" in row else {})
    brightness = finish.get("PaintScale", default["PaintScale"]) / default["PaintScale"]
    highlight = 1.0
    if metallic and ("SpecularAmount2" in finish or "SpecularAmount3" in finish):
        highlight = ((finish.get("SpecularAmount2", default["SpecularAmount2"])
                      + finish.get("SpecularAmount3", default["SpecularAmount3"]))
                     / (default["SpecularAmount2"] + default["SpecularAmount3"]))
    return brightness, highlight


HUE_TINT_DEGREES = 20     # hue distance of the library paint from the source colour that gets tinted
HUE_TINT_CHROMA = 15      # sRGB max - min of the (calibrated) source colour: greys keep the library paint


def hue_tint(rgb, material_rgb):
    """Per-channel linear factors taking the library paint's colour to the calibrated source colour, when its hue
    is HUE_TINT_DEGREES off a coloured source; else None. FH4 draws the material's own PaintColor, not the slot
    RGB: FM4 FOR_Thunderbird_57 pink 0xdbbabf drew as champagnebeigeford (owner, 2026-12-13), FER_360_99 light
    blue as biancoavus white; 92 of 2629 fleet04 colours. EXPANDED_GARAGE_PAINT_TINT=off: none."""
    import colorsys
    if os.environ.get("EXPANDED_GARAGE_PAINT_TINT") == "off":
        return None
    target = calibrated(rgb)
    if max(target) - min(target) < HUE_TINT_CHROMA:
        return None
    h1 = colorsys.rgb_to_hls(*(c / 255 for c in target))[0] * 360
    h2 = colorsys.rgb_to_hls(*(c / 255 for c in material_rgb))[0] * 360
    if min(abs(h1 - h2), 360 - abs(h1 - h2)) < HUE_TINT_DEGREES:
        return None
    return tuple(((max(t, 1.0) / 255) ** 2.2) / ((max(m, 1.0) / 255) ** 2.2) for t, m in zip(target, material_rgb))


def local_material(member, brightness, highlight, tint=None):
    """The library paint `member` with its PaintColor (linear) times `brightness`, capped so no channel passes 1,
    and FlakeAmount times `highlight` (0..1): (bytes, receipt) or None without a PaintColor. The MTPR keeps its
    records, types and GUIDs (fh4_mtpr.patch); the MATL parent shader and every other blob stay byte for byte."""
    from . import fh4_mtpr
    from .fh4 import library_member, previous_readers
    raw = library_member(str(LIBRARY), member)
    _, geometry = previous_readers()
    blob = next(b for b in geometry.blobs(raw) if b["tag"] == "MTPR")
    mtpr = raw[blob["offset"]:blob["offset"] + blob["size"]]
    values = fh4_mtpr.values(mtpr, blob["version"])
    colour = values.get(PAINT_COLOR)
    if colour is None:
        return None
    if tint is not None:
        colour = (*(min(1.0, c * f) for c, f in zip(colour[:3], tint)), colour[3])
    applied = min(brightness, 1.0 / max(max(colour[:3]), 1e-6)) if brightness > 1 else brightness
    changes = {PAINT_COLOR: (*(c * applied for c in colour[:3]), colour[3])}
    receipt = {"template": member, "brightness": round(brightness, 4), "brightness_applied": round(applied, 4),
               **({"tint": [round(f, 4) for f in tint]} if tint is not None else {})}
    if highlight != 1.0 and FLAKE_AMOUNT in values:
        changes[FLAKE_AMOUNT] = min(1.0, max(0.0, values[FLAKE_AMOUNT] * highlight))
        receipt.update(highlight=round(highlight, 4), flake=[round(values[FLAKE_AMOUNT], 4),
                                                              round(changes[FLAKE_AMOUNT], 4)])
    patched = fh4_mtpr.patch(mtpr, changes, blob["version"])
    if len(patched) != len(mtpr):
        raise ValueError(f"Paint MTPR changed size: {member}")
    return raw[:blob["offset"]] + patched + raw[blob["offset"] + blob["size"]:], receipt


def paint_scales(read):
    """{Sequence: body PaintScale} from FM4 ColorShaderSettings<N>.xml (N = Combo_Colors Sequence; LAM_Gallardo_05
    1, 4, 9 of 9 colours: 0.8). `read(name)` -> bytes or None. Relative to the finish default (manufacturer_colors; Shared.zip
    ShaderSettings/Normal.xml body). EXPANDED_GARAGE_PAINT_SCALE=off: none."""
    import os
    import re
    if os.environ.get("EXPANDED_GARAGE_PAINT_SCALE") == "off":
        return {}
    out = {}
    for sequence in range(1, 256):
        raw = read(f"/colorshadersettings{sequence}.xml")
        if raw is None:
            continue
        body = re.search(r"<body>(.*?)</body>", raw.decode("utf-8-sig", "replace"), re.S | re.I)
        value = body and re.search(r'<PaintScale\s+value\s*=\s*"([^"]+)"', body.group(1), re.I)
        if value:
            scale = float(value.group(1))
            if 0 < scale <= 4:
                out[sequence] = scale
    return out


def matte_paint(member):
    name = member.rsplit("/", 1)[-1]
    return member.startswith(PAINT_FOLDERS) and "matt" in name and not any(w in name for w in ("carbon", "liver"))


def matte_colors(read):
    """Sequences whose ColorShaderSettings<N>.xml body has FresnelScalar 0: no clear-coat reflection, the
    Shared ShaderSettings/Matte.xml finish (FH1 FOR_FocusRS500_10 colour 1). EXPANDED_GARAGE_MATTE_PAINT=off: none."""
    import os
    import re
    if os.environ.get("EXPANDED_GARAGE_MATTE_PAINT") == "off":
        return set()
    out = set()
    for sequence in range(1, 256):
        raw = read(f"/colorshadersettings{sequence}.xml")
        if raw is None:
            continue
        body = re.search(r"<body>(.*?)</body>", raw.decode("utf-8-sig", "replace"), re.S | re.I)
        value = body and re.search(r'<FresnelScalar\s+value\s*=\s*"([^"]+)"', body.group(1), re.I)
        if value and float(value.group(1)) == 0.0:
            out.add(sequence)
    return out


def unpack_rgb(value):
    return ((value >> 16) & 0xFF, (value >> 8) & 0xFF, value & 0xFF)


LIVERY_MATERIAL = "exterior_misc/carpaint_livery.materialbin"


def manufacturer_colors(colors, available, stripes=None, livery=False, owner=None, payloads=None):
    """colors: Combo_Colors rows (Sequence, RGB, Metallic). Returns (bytes, receipt). `livery`: every colour also
    carries the race livery in slot 2 (flag 2, the paint RGB, exterior_misc/carpaint_livery), as native race
    cars do; the game draws the carbin's livery models (material flag 2) only for such a colour."""
    rows = sorted(colors, key=lambda r: r["Sequence"])
    if not 0 < len(rows) < 256:
        raise ValueError("Manufacturer colour count must be 1..255")
    payload = bytearray([len(rows)])
    receipt = []
    for row in rows:
        rgb = swatch = unpack_rgb(int(row["RGB"]))
        brightness, highlight = relative_finish(row)
        local = None
        template = tint = None
        if owner and payloads is not None and LIBRARY is not None:
            template = nearest_material(swatch, bool(row["Metallic"]), available, matte=bool(row.get("Matte")))
            tint = hue_tint(swatch, palette()[template]["rgb"])
        if (template is not None and os.environ.get("EXPANDED_GARAGE_PAINT_FINISH") != "library"
                and (abs(brightness - 1) > 1e-3 or abs(highlight - 1) > 1e-3 or tint is not None)):
            # Own material per colour (fh4-factory-paint-audit): the swatch's native paint with the source's
            # brightness and highlight, in the car's archive, as native CAP_T1_13 and ALF_8C_HE_08 carry theirs.
            # A paint of another hue is tinted to the source colour (hue_tint).
            made = local_material(template, brightness, highlight, tint)
            if made is not None:
                entry_name = f"{LOCAL_FOLDER}/factory_{row['Sequence']:03d}.materialbin"
                payloads[entry_name] = made[0]
                local = (f"Game:\\Media\\Cars\\{owner}\\" + entry_name.replace("/", "\\"), template, made[1])
        # PaintScale is relative to the finish's own default (FM4/FH1 Shared ShaderSettings: Normal.xml 1.0,
        # Metallic.xml 0.5): FH1 writes 0.5 into every plain metallic's file, and FM4 LAM_Gallardo_05 Giallo Fly's
        # 0.8 draws it 1.6 times brighter than a plain metallic, not darker (fh4-factory-paint-audit VERDICT.md:
        # read against 1.0, 68 of 79 colours took a darker paint). With an own material (above) the paint itself
        # carries the scale; otherwise (EXPANDED_GARAGE_PAINT_FINISH=library) only a darker library paint is
        # reachable (a brighter one clips) and brighter ones keep the swatch's paint.
        scale = brightness
        if scale < 1.0 and local is None:
            rgb = scaled_rgb(rgb, scale)
        member = local[1] if local else nearest_material(rgb, bool(row["Metallic"]), available,
                                                          matte=bool(row.get("Matte")))
        stripe = (stripes or {}).get(row["Sequence"])
        slots = [(0x1d, rgb, local[0] if local else member)]
        entry = {"sequence": row["Sequence"], "rgb": list(rgb), "metallic": bool(row["Metallic"]),
                 **({"matte": True} if row.get("Matte") else {}),
                 **({"paint_scale": row["PaintScale"], "relative_scale": round(scale, 4)} if "PaintScale" in row else {}),
                 **({"local": {"path": local[0], **local[2]}} if local else {}),
                 "material": member, "material_rgb": palette()[member]["rgb"]}
        if stripe is not None:
            stripe_member = nearest_material(stripe, False, available)
            slots.append((2, stripe, stripe_member))
            entry["stripe"] = {"rgb": stripe, "material": stripe_member, "source": row["BaseTexture"]}
        elif livery:
            slots.append((2, rgb, LIVERY_MATERIAL))
            entry["livery"] = LIVERY_MATERIAL
        payload.append(len(slots))
        for flag, colour, art in slots:
            path = (art if art.startswith("Game:") else LIBRARY_PREFIX + art.replace("/", "\\")).encode("ascii")
            if len(path) > 255:
                raise ValueError(f"Paint material path too long: {art}")
            payload += struct.pack("<I3fB", flag, *(c / 255 for c in colour), len(path)) + path
        receipt.append(entry)
    if stripes:
        payload += b"\0\0"
    return bundle([Chunk("MNCL", (1, 1), bytes(payload))]), receipt


def read_manufacturer_colors(data, *, include_stripes=False, owner=None):
    """Parse a generated file back into [(rgb floats, library member)]. With `owner` (the car's archive stem) the
    primary slot may name the car's own paint (manufacturer_colors local): its member is returned as
    `self:<archive member>`, e.g. self:materials/carcolors/factory_004.materialbin."""
    own = f"Game:\\Media\\Cars\\{owner}\\".casefold() if owner else None
    if data[:4] != b"burG" or data[20:24] != b"LCNM":
        raise ValueError("Unexpected ManufacturerColors bundle")
    offset, size = struct.unpack_from("<II", data, 20 + 12)
    payload = data[offset:offset + size]
    count, o, result = payload[0], 1, []
    for _ in range(count):
        slots = payload[o]
        o += 1
        if slots not in (1, 2):
            raise ValueError("Unexpected ManufacturerColors record slot count")
        for slot in range(slots):
            flag, *rgb, length = struct.unpack_from("<I3fB", payload, o)
            o += 17
            path = payload[o:o + length].decode("ascii")
            o += length
            local = own is not None and slot == 0 and path.casefold().startswith(own)
            if flag != (0x1d if slot == 0 else 2) or not (local or path.casefold().startswith(LIBRARY_PREFIX.casefold())):
                raise ValueError("Invalid ManufacturerColors paint slot")
            if not all(0 <= v <= 1 for v in rgb):
                raise ValueError("Invalid ManufacturerColors swatch RGB")
            if local:
                result.append((tuple(rgb), "self:" + path[len(own):].replace("\\", "/").lower()))
            elif slot == 0 or include_stripes:
                result.append((tuple(rgb), path[len(LIBRARY_PREFIX):].replace("\\", "/").lower()))
    if payload[o:] not in (b"", b"\0\0"):
        raise ValueError("Trailing ManufacturerColors bytes")
    return result
