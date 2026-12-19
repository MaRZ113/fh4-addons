"""FM4 source textures on native FH4 shaders: the car, lamp and wheel atlases and the shared grille tiles.

FM4 binds a texture to a technique by sampler name, per model LOD: LOD0 models read `<atlas>_LOD0.xds`, LOD1-5
models `<atlas>.xds`, a separate layout (Integra trunk emblem: UV 0.19-0.23 in nodamage_LOD0, 0.00-0.87 in
nodamage). One texture for all LODs drew the far models with the wrong art. The near MatI keeps the source
technique name; draws on LOD1-5 get a MatI named `<technique>_lod15` with the far texture (fh4_model.assemble).
"""

from dataclasses import replace
from pathlib import Path
import os
import re
import xml.etree.ElementTree as ET
import uuid

import numpy as np

from . import fh4_mtpr, fh4_stripe_masks
from .fh4_material_contract import (ATLAS_PLASTIC_GLOSS, BRAKE_ATLAS_GLOSS, EXTERIOR_ATLAS_GLOSS,
                                    EXTERIOR_ATLAS_MATERIAL, EXTERIOR_ATLAS_PLASTIC, EXTERIOR_STICKER, GRILLE_MESH, STRIPE_ART,
                                    COCKPIT_ATLAS_MATERIAL, RIM_AB, RIM_PAINT, RIM_PAINT_COLOR, RIM_PAINT_DIFFUSE,
                                    RIM_LAYERS, RIM_PAINT_TEXTURE_SWITCH, RIM_SOLID_FINISH, SHARED_FRAME_GLOSS,
                                    STRIPE_PAINT, TINTED_LENSES, WHEEL_ATLAS_GLOSS, WHEEL_ATLAS_SURFACES, atlas_source)

FAR = "_lod15"
FOLDER = "textures/exterior/swatches/"
LIVERY_FOLDER = "textures/livery/swatches/"
DIFFUSE = 0x810e7224   # CH1 diffuse (badge, plastic_ch1_custom_diffusemap, sticker, int_ch1diff...)
OPACITY = 0x698ca64f   # CH1 opacity mask (sticker, metal_ch1_custom)
# exterior_misc/carpaint_livery: the livery diffuse (native race cars bind <car>_Livery_00N_DIFF here) and the
# mask the Ford GT stripe binds (default defaultshader_glos).
LIVERY_DIFFUSE = 0xBCAB0B74
LIVERY_MASK = 0xDDB62493
LENS_TINT = 0x1925d9bf  # gls_colored tint colour (library red 0.305, 0.003, 0.001)
LENS_TINT_PEAK = 0.305
# Native amber lenses (gls_colored ls_amber/ls_colored over 649 MatIs of the stock cars) peak at 1.0, median
# (1.0, 0.223, 0.0); the library red 0.305 made FM amber lenses ~3x darker than stock and the indicator behind
# them read as dark glass (owner, fixes16: TZ3, Virage, Cayman R, Saab 99, NSX '05).
# EXPANDED_GARAGE_AMBER_LENS_PEAK=0.305: as before.
AMBER_LENS_TINT_PEAK = float(os.environ.get("EXPANDED_GARAGE_AMBER_LENS_PEAK", "1.0"))


def lens_peak(label):
    """Linear peak of a tinted lens's transmission: native amber for amber lenses, the library red otherwise."""
    from .fh4_material_contract import canonical
    return AMBER_LENS_TINT_PEAK if canonical(label.casefold()) == "detail_glass_amber" else LENS_TINT_PEAK
STICKER_GLOSS = 0.9
RIM_LAYER_GLOSS = 0.5   # the layer's own sheen over the painted rim
GRILLE_SOURCES = {"grille1": "/shared/grille1_alpha.xds", "grille2": "/shared/grille2_alpha.xds",
                  "bumper_frame": "/shared/bumper_frame.xds", "rotor0": "/shared/rotor0.xds"}
ATLASES = {"body": ("/nodamage_lod0.xds", "/nodamage.xds"), "lights": ("/lights_lod0.xds", "/lights.xds"),
           "wheel": ("/wheel_lod0.xds", "/wheel.xds"), "cabin_badge": ("/interior_lod0.xds", "/interior.xds")}
# Inner rim of a cabin badge's alpha that stays opaque, in texels of the 512 cockpit atlas (~1 mm each on the
# RUF horn pad, logo strokes 8-12 texels wide).
BADGE_EDGE_TEXELS = 2
# Matte: at 0.7 the slightly tilted horn-pad quad caught the windscreen in its upper strokes only and the outline
# read in two tones (owner, visual-55).
CABIN_BADGE_GLOSS = 0.15
FM4_PAINT_SCALES = {'plastic':.75,'plastic2':.75,'misc':.25,'reflector':.75,'textured_reflector':.30}
F0_A, F0_B = 0x1f9b6488, 0x9114636b
REFLECTORS = frozenset(("reflector", "textured_reflector"))
CARBON_FLAT = "exterior_misc/carbonfiber_flat.materialbin"
CARBON_WEAVE = "exterior_misc/carbonfiber_005.materialbin"
CARBON_NORMAL = 0xf9e8078d


def reflector_template(library):
    from .fh4 import REFLECTOR_GLOSS, library_mtpr

    block, version = library_mtpr(library, EXTERIOR_ATLAS_MATERIAL + ".materialbin")
    values = {"CH1DiffColTextureSwitchBool": 1, "CH1OpacityMaskSwitchBool": 0,
              "DiffuseColorGroupColorParam": (1.0, 1.0, 1.0, 1.0), "GlossA_floatVal": REFLECTOR_GLOSS}
    return fh4_mtpr.patch(block, values, version), tuple(version)


def reflector_parameters(textures, label, far, block, version, settings):
    """Replace the opaque reflector's premultiplied glow texture with straight RGB."""
    suffixes = ATLASES["lights"][::-1] if far else ATLASES["lights"]
    suffix = next((name for name in suffixes if textures.pixels(name) is not None), None)
    if suffix is None:
        return None
    diffuse = textures.swatch(suffix, "diff")
    member = EXTERIOR_ATLAS_MATERIAL + ".materialbin"
    block = source_finish(block, version, label, member, settings)
    return tuple(version), fh4_mtpr.set_textures(block, {DIFFUSE: diffuse}, version)


def aero_carbon(label, kind, component):
    """Select exterior aero surfaces independently of optical housings."""
    return (kind == "exterior" and label.casefold() in ("carbon_fiber", "carbon_fiber2", "carbon_fiber3")
            and component.casefold().startswith(("bumperf", "bumperr", "skirt", "wing", "diffuser", "splitter")))


def bumper_plastic(label, kind, component):
    return (kind == "exterior" and label.casefold().removesuffix(FAR) == "plastic2"
            and component.casefold().startswith(("bumperf", "bumperr")))


def matte_bumper_plastic(block, version):
    """Reduce the narrow highlight on dark, diffuse-textured bumper plastic."""
    return tuple(version), fh4_mtpr.patch(block, {"GlossA_floatVal": 0.20}, version)


def detached_reflectors(kind, component, draws):
    """Limit the reflector experiment to bumper parts without a lamp or lens layer."""
    from .fh4_material_contract import LAMP_SURFACES

    return (kind == "exterior" and component.casefold().startswith(("bumperf", "bumperr"))
            and all(not d.source_material.casefold().startswith(("detail_glass", "lights_gls"))
                    and d.source_material.casefold() not in LAMP_SURFACES | {"glass", "lights_glass", "red_glass"}
                    for d in draws))


def carbon_parameters(library):
    """Use the native aero weave in the existing opaque carbon shader family."""
    from . import fh4, fh4_model

    if (fh4_model.render_bucket(CARBON_FLAT, False) != fh4_model.render_bucket(CARBON_WEAVE, False)
            or fh4_model.atst(CARBON_FLAT, False) != fh4_model.atst(CARBON_WEAVE, False)
            or fh4.material_flags()[CARBON_FLAT] != fh4.material_flags()[CARBON_WEAVE]):
        raise ValueError("Native carbon materials differ in render state")
    block, version = fh4.library_mtpr(library, CARBON_WEAVE)
    return tuple(version), block


def carbon_normal_parameters(library, textures):
    """Use the authored DXN X/Y weave with the native FH4 constant finish and render state."""
    from io import BytesIO

    from PIL import Image

    from . import fh4, fh4_model
    from .fh4_presentation import mip_header

    raw = textures.raw_member(textures.root, textures.ir, "/shared/carbonfibernormal.xds")
    if raw is None or textures.codec is None:
        return None
    # The convenience XDS preview decoder treats ATI2 as DXT5. DDS preserves both normal channels.
    from dsfforza.formats import xds

    blocks, width, height, fourcc = xds.untile(raw)
    if fourcc != b"ATI2" or width != height or width < 4 or width & (width - 1):
        raise ValueError("Expected a square power-of-two FM4 carbon DXN map")
    with Image.open(BytesIO(xds.dds_bytes(blocks, width, height, fourcc))) as image:
        xy = image.convert("RGB")
    mips = []
    while True:
        axes = np.asarray(xy)[..., :2]
        centered = axes.astype(np.float32) * (2 / 255) - 1
        z = np.sqrt(np.maximum(0, 1 - np.sum(centered * centered, axis=2)))
        rgba = np.empty((*axes.shape[:2], 4), dtype=np.uint8)
        rgba[..., :2] = axes
        rgba[..., 2] = np.rint((z + 1) * 127.5).astype(np.uint8)
        rgba[..., 3] = 255
        mips.append(rgba.tobytes())
        if xy.width == 1:
            break
        xy = xy.resize((xy.width // 2, xy.height // 2), Image.Resampling.BOX)
    ident = uuid.uuid5(uuid.NAMESPACE_URL, f"urn:fh4-expanded-garage:{textures.alias}:fm4-carbon-normal")
    member = FOLDER + f"{textures.alias}_carbonfiber_nrml_{ident}.swatchbin"
    header = mip_header(ident.bytes_le, width, height, 13, [len(mip) for mip in mips])
    textures.payloads[member] = fh4_model.bundle([fh4_model.Chunk("TXCB", (0, 0), b"".join(mips),
        (fh4_model.metadata("TXCH", header, 0),))])
    version, block = carbon_parameters(library)
    return version, fh4_mtpr.set_textures(block, {CARBON_NORMAL: fh4.virtual(textures.alias, member)}, version)


def source_finish(block, version, label, member, settings=None):
    """Map supported FM4 technique settings to FH4 without changing its texture slots."""
    name = label.casefold().removesuffix(FAR)
    if (name in FM4_PAINT_SCALES and member in
            {EXTERIOR_ATLAS_PLASTIC+'.materialbin',EXTERIOR_ATLAS_MATERIAL+'.materialbin'}):
        scale = FM4_PAINT_SCALES[name]
        override = settings.find(f'{name}/PaintScale') if settings is not None else None
        if override is not None:
            scale = float(override.get('value'))
        if not np.isfinite(scale) or scale<0:
            raise ValueError(f'Invalid FM4 PaintScale for {name}')
        values = {'DiffuseColorGroupColorParam':(scale,scale,scale,1.)}
        if name=='textured_reflector':
            # FM4 has zero additional SpecularAmount on this technique. Keep a small dielectric response.
            available = fh4_mtpr.values(block,version)
            values.update({key:(.045,.045,.045,1.) for key in (F0_A,F0_B) if key in available})
        return fh4_mtpr.patch(block,values,version)
    if name.startswith(('grille1','grille2')) and member==GRILLE_MESH+'.materialbin':
        # The shared FM4 grille technique carries a dark cutout texture, not a polished aluminium surface.
        # Use the native blend/cutout shader with a dielectric response for this imported material class.
        return fh4_mtpr.patch(block,{F0_A:(.035,.035,.035,1.),F0_B:(.035,.035,.035,1.),
                                     0x0e29312a:(.28,.28,.28,1.),
                                     'GlossA_floatVal':.35,'GlossB_floatVal':.40},version)
    return block


def finish_settings(root, ir):
    from .fh4 import raw_member
    raw = raw_member(root,ir,'/shadersettings.xml')
    return ET.fromstring(raw.decode('utf-8-sig').strip()) if raw else None


def far_name(label):
    return label + FAR


class Textures:
    """Decoded FM4 textures of the car and the swatchbins written for them."""

    def __init__(self, root, ir, alias):
        from .fh4 import raw_member
        from .fh4_presentation import xds_codec
        self.root, self.ir, self.alias = root, ir, alias.casefold()
        self.raw_member = raw_member
        self.codec = xds_codec(None)
        self.decoded, self.payloads, self.paths = {}, {}, {}

    def pixels(self, suffix):
        if suffix not in self.decoded:
            data = self.raw_member(self.root, self.ir, suffix)
            if data is None or self.codec is None:
                self.decoded[suffix] = None
            else:
                width, height, rgba = self.codec[0](data)
                self.decoded[suffix] = np.frombuffer(bytes(rgba), np.uint8).reshape(height, width, 4)
        return self.decoded[suffix]

    def combination_atlases(self, suffix):
        """The manufacturer colour atlases of `suffix`'s LOD, same size as it."""
        base = self.pixels(suffix)
        lod0 = "_lod0" in suffix.casefold()
        return [p for p in (self.pixels(f"/{stem}_lod0.xds" if lod0 else f"/{stem}.xds")
                            for stem in combination_stems(self.ir)) if p is not None and p.shape == base.shape]

    def vary_weight(self, suffix):
        """Soft form of `varying`, None with one atlas: the fill coverage of fh4_stripe_masks
        (EXPANDED_GARAGE_STRIPE_MASKS=legacy: paint_vary_weight), the tone closeness of a one-atlas car."""
        key = ("vary_weight", suffix)
        if key not in self.decoded:
            base = self.pixels(suffix)
            self.decoded[key] = None
            if base is not None and self.varying(suffix) is not None:
                others = self.combination_atlases(suffix)
                self.decoded[key] = ((paint_vary_weight(base, others) if fh4_stripe_masks.legacy()
                                      else self.coverage(suffix)) if len(others) >= 2 else
                                     tone_weight(base, TONES[tone_key(self.ir)]) if tone_key(self.ir) in TONES
                                     else None)
                if (self.decoded[key] is not None
                        and os.environ.get("EXPANDED_GARAGE_STRIPE_BORDER") == "stripe"):
                    self.decoded[key] = stripe_border_to_vary(base, self.decoded[key])
        return self.decoded[key]

    def coverage(self, suffix):
        """fh4_stripe_masks fill coverage `v` of the body atlas `suffix` (two or more colour atlases)."""
        key = ("coverage", suffix)
        if key not in self.decoded:
            self.decoded[key] = stripe_coverage(self, suffix)
        return self.decoded[key]

    def stripe_masks(self, suffix):
        """(opac_vary, opac_fixed) as 0..1 arrays of the body atlas `suffix`, None without a split: the two
        layers' masks from one coverage model (their sum is the atlas alpha)."""
        if self.pixels(suffix) is None or self.varying(suffix) is None:
            return None
        weight = self.vary_weight(suffix)
        if weight is None:   # SINGLE_ATLAS_ART=on: every opaque texel fixed
            weight = self.varying(suffix).astype(np.float32)
        alpha = self.pixels(suffix)[..., 3].astype(np.float32) / 255
        return alpha * weight, alpha * (1.0 - weight)

    def varying(self, suffix):
        """Opaque texels of the body atlas `suffix` whose colour changes with the paint combination, or None when
        the car has one atlas. FM4 manufacturer colours name their own body atlas (Combo_Colors.BaseTexture:
        POR_997GT3RS_07 nodamage, nodamagegreen, nodamageorange); the stripe changes (black, orange), the wing
        and trim art stays black in all of them."""
        key = ("varying", suffix)
        if key not in self.decoded:
            self.decoded[key] = paint_varying(self, suffix)
        return self.decoded[key]

    def swatch(self, suffix, role, scale=1.0, livery=False, base=None, used=None):
        """Game path of the swatchbin for `suffix`: role 'diff' (opaque RGB, times `scale` in linear light),
        'opac' (alpha as grey) or 'rimpaint' (rim_paint_layer against the sRGB rim level `base`).
        `used`: (rim label, rim_texels) of the rim a layer lies on; its label names the file, as two rims of one
        wheel share the atlas."""
        key = (suffix, role, scale, livery, base, used and used[0])
        if key in self.paths:
            return self.paths[key]
        pixels = self.pixels(suffix)
        if pixels is None:
            self.paths[key] = None
            return None
        from .fh4_presentation import swatch_bc7
        image = pixels.copy()
        mask = None
        if role == "opac_art":
            # Coverage is linear. A middle grey read from an sRGB map only
            # covers ~21%, eroding the fine strokes on FM2 sponsor decals.
            mask = pixels[..., 3].astype(np.float32) / 255
        elif role == "opac":
            image[..., :3] = pixels[..., 3:4]
        elif role in ("opac_vary", "opac_fixed"):
            weight = self.vary_weight(suffix)
            if weight is None:   # SINGLE_ATLAS_ART=on: every opaque texel fixed
                weight = self.varying(suffix).astype(np.float32)
            share = weight if role == "opac_vary" else 1.0 - weight
            image[..., :3] = np.round(pixels[..., 3].astype(np.float32) * share).astype(np.uint8)[..., None]
            if not fh4_stripe_masks.legacy():
                mask = self.stripe_masks(suffix)[0 if role == "opac_vary" else 1]
        elif role == "art":
            # The fixed art's own colour (fh4_stripe_masks.fixed_colour): its antialiased texels carry the base
            # atlas's fill colour too (white on CHE_CorvetteGS_10), a light rim along the outline over any paint.
            weight = self.vary_weight(suffix)
            if weight is not None:
                image[..., :3] = fh4_stripe_masks.fixed_colour(pixels, weight)
        elif role == "outline":
            image[..., :3] = badge_outline(pixels)
        elif role == "rim":
            # Edge texels blend the logo with the pad behind it; spread the logo colour over the rim.
            image[..., :3] = grey_dilate(pixels[..., :3], BADGE_EDGE_TEXELS)
        elif role == "edge":
            image[..., :3] = badge_edge(pixels[..., 3])[..., None]
        elif role == "rimlayer":
            image[..., :3] = rim_paint_layer(pixels, base, scale, used and used[1])[..., :3]
        elif role == "rimlayeralpha":
            image[..., :3] = rim_paint_layer(pixels, base, scale, used and used[1])[..., 3:4]
        elif scale != 1.0:
            linear = (pixels[..., :3].astype(np.float32) / 255) ** 2.2 * scale
            image[..., :3] = np.round(255 * np.clip(linear, 0, 1) ** (1 / 2.2)).astype(np.uint8)
        if role != "livery":
            image[..., 3] = 255   # swatch() premultiplies; colour and mask go in separate textures
        stem = suffix.strip("/").replace("/", "_").rsplit(".", 1)[0]
        if scale != 1.0:
            stem += f"_x{int(round(scale * 100)):03d}"
        if base is not None:
            stem += f"_b{int(round(base)):03d}"
        if used is not None and used[0] != "rim":
            stem += "_" + used[0]
        folder = FOLDER
        if livery:
            # Native race liveries: Textures/Livery/Swatches/<car>_Livery_00N_DIFF (PEU_207Super2000_07, KOE_CCGT_08,
            # 86 of 307 HasRaceLivery cars); in the exterior swatch folder the shells drew nothing (owner).
            folder = LIVERY_FOLDER
            self.livery_index = getattr(self, "livery_index", 0) + 1
            name = f"{self.alias}_livery_{self.livery_index:03d}_diff"
        else:
            name = f"{self.alias}_{stem}_{role}"
        name += f"_{uuid.uuid5(uuid.NAMESPACE_URL, f'urn:fh4-expanded-garage:{self.alias}:{stem}:{role}')}"
        if mask is not None:
            # Linear BC4 with box-filtered mips, as the native FH4 opacity masks (fh4_stripe_masks).
            self.payloads[folder + name + ".swatchbin"] = fh4_stripe_masks.swatch(name, mask)
        else:
            self.payloads[folder + name + ".swatchbin"] = swatch_bc7(name, image.shape[1], image.shape[0],
                                                                     image.tobytes())
        path = "\\".join(("Game:", "Media", "cars", self.alias, *folder.strip("/").split("/"), "")) + name + ".swatchbin"
        self.paths[key] = path
        return path


PAINT_VARY_LEVELS = 24


def combination_stems(ir):
    """Distinct body atlas stems of the manufacturer colours (Combo_Colors.BaseTexture 'nodamage*.tga')."""
    tables = ir.get("sections", {}).get("physics", {}).get("data", {}).get("tables", {})
    stems = []
    for row in tables.get("Combo_Colors", ()):
        texture = str(row.get("record", {}).get("BaseTexture") or "").casefold()
        stem, _, extension = texture.rpartition(".")
        if extension == "tga" and stem.startswith("nodamage") and stem not in stems:
            stems.append(stem)
    return stems


TONES = {}
TONE_RANGE = 40      # sRGB max-channel distance from the tone that still counts as the tone


def tone_key(ir):
    return (ir.get("vehicle", {}).get("media_name"), ir.get("vehicle", {}).get("source_game"))


def register_tone(ir, rgb):
    """The second tone of a one-atlas car (fh4.single_atlas_tone): its texels vary with the paint."""
    TONES[tone_key(ir)] = tuple(rgb)


def tone_weight(base, tone):
    """0..1 closeness of each opaque texel to `tone` (soft over the last third of TONE_RANGE)."""
    distance = np.abs(base[..., :3].astype(np.float32) - np.asarray(tone, np.float32)).max(axis=-1)
    weight = np.clip((TONE_RANGE - distance) / (TONE_RANGE / 3), 0, 1)
    return np.where(base[..., 3] >= 128, weight, 0.0).astype(np.float32)


def paint_varying(textures, suffix):
    """See Textures.varying. EXPANDED_GARAGE_STRIPE_SPLIT=off: None (one stripe colour for all opaque art)."""
    if os.environ.get("EXPANDED_GARAGE_STRIPE_SPLIT") == "off" or textures.ir["vehicle"].get("source_game") == "fh1":
        return None
    base = textures.pixels(suffix)
    if base is None:
        return None
    lod0 = "_lod0" in suffix.casefold()
    others = []
    for stem in combination_stems(textures.ir):
        pixels = textures.pixels(f"/{stem}_lod0.xds" if lod0 else f"/{stem}.xds")
        if pixels is not None and pixels.shape == base.shape:
            others.append(pixels)
    if len(others) < 2 and tone_key(textures.ir) in TONES:
        return tone_weight(base, TONES[tone_key(textures.ir)]) >= 0.5
    if len(others) < 2:
        # One atlas: nothing tells stripe from fixed art. Drawn all as fixed art in the atlas colour (fix09), the
        # VW_GolfGTi_06 brake-duct panels behind the front bumper (24 body triangles on opaque dark texels) showed
        # bright white in game from every side (owner, fix10). Those cars keep the paint-coloured stripe layer they
        # had before fix09. EXPANDED_GARAGE_SINGLE_ATLAS_ART=on: all fixed art as in fix09.
        if os.environ.get("EXPANDED_GARAGE_SINGLE_ATLAS_ART") == "on":
            return np.zeros(base.shape[:2], bool)
        return None
    return paint_vary_weight(base, others) >= 0.5


def stripe_coverage(textures, suffix):
    """Fill coverage of the body atlas `suffix` (fh4_stripe_masks): reconstructed from its colour atlases, and for
    the LOD1-5 atlas taken from the LOD0 coverage wherever the two atlases agree at half size."""
    from . import fh4_cache

    base = textures.pixels(suffix)
    others = textures.combination_atlases(suffix)
    alpha = base[..., 3].astype(np.float32) / 255

    def own(alpha, atlases):
        return fh4_cache.cached_array(f"stripe-coverage-v{fh4_stripe_masks.VERSION}", ("expanded_garage.fh4_stripe_masks",),
                                      (alpha, [a[..., :3] for a in atlases]),
                                      lambda: fh4_stripe_masks.reconstruct(alpha, atlases))

    v = own(alpha, others)
    if "_lod0" not in suffix.casefold():
        near = textures.pixels(suffix.replace(".xds", "_lod0.xds"))
        if near is not None and near.shape[:2] == tuple(2 * s for s in base.shape[:2]):
            near_suffix = suffix.replace(".xds", "_lod0.xds")
            near_others = textures.combination_atlases(near_suffix)
            stems = len(combination_stems(textures.ir))
            if len(near_others) == len(others) == stems:
                near_alpha = near[..., 3].astype(np.float32) / 255
                agree = fh4_stripe_masks.lod_agreement(near_alpha, near_others, alpha, others)
                v = fh4_stripe_masks.far_from_near(near_alpha, textures.coverage(near_suffix), alpha, agree, v)
    return v


def box_blur(image, passes=2):
    """3x3 mean, `passes` times (edge-padded)."""
    out = image.astype(np.float32)
    for _ in range(passes):
        padded = np.pad(out, 1, mode="edge")
        out = sum(padded[1 + dy:padded.shape[0] - 1 + dy, 1 + dx:padded.shape[1] - 1 + dx]
                  for dy in (-1, 0, 1) for dx in (-1, 0, 1)) / 9
    return out


def paint_vary_weight(base, others):
    """0..1 share of each opaque texel's colour that changes with the paint: the spread between the combination
    atlases on a soft ramp around PAINT_VARY_LEVELS, smoothed over 5x5 texels. A hard per-texel cut left the
    CHE_CorvetteGS_10 hash marks ragged, the fixed grey outline showing through in steps (owner, 2026-12-10)."""
    rgb = np.stack([p[..., :3].astype(np.int16) for p in others])
    spread = (rgb.max(axis=0) - rgb.min(axis=0)).max(axis=-1).astype(np.float32)
    ramp = np.clip((spread - PAINT_VARY_LEVELS / 2) / PAINT_VARY_LEVELS, 0, 1)
    if os.environ.get("EXPANDED_GARAGE_STRIPE_SPLIT") == "hard":
        ramp = (spread > PAINT_VARY_LEVELS).astype(np.float32)
    else:
        ramp = box_blur(ramp)
    return np.where(base[..., 3] >= 128, ramp, 0.0).astype(np.float32)


def grey_dilate(rgb, steps):
    """Per-channel 3x3 maximum, `steps` times."""
    out = rgb
    for _ in range(steps):
        padded = np.pad(out, ((1, 1), (1, 1), (0, 0)), mode="edge")
        out = np.max([padded[1 + dy:padded.shape[0] - 1 + dy, 1 + dx:padded.shape[1] - 1 + dx]
                      for dy in (-1, 0, 1) for dx in (-1, 0, 1)], axis=0)
    return out


BADGE_DETAIL_STD = 10.0


def badge_outline(pixels, width=BADGE_EDGE_TEXELS, reach=12):
    """Atlas RGB with each alpha shape filled by the local colour around it, except its inner rim (which takes
    the logo colour spread over the antialiased edge): the FM4 cabin logo as a raised outline on the pad."""
    rgb = pixels[..., :3].astype(np.float64)
    solid = pixels[..., 3] >= 128
    edge = badge_edge(pixels[..., 3], width) > 0
    background = ~solid
    total = np.where(background[..., None], rgb, 0.0)
    count = background.astype(np.float64)
    # Box mean of the background over (2*reach+1)^2 texels via integral images.
    def box(a):
        c = np.cumsum(np.cumsum(np.pad(a, ((reach + 1, reach), (reach + 1, reach)) + ((0, 0),) * (a.ndim - 2),
                                       mode="edge"), 0), 1)
        k = 2 * reach + 1
        return c[k:, k:] - c[:-k, k:] - c[k:, :-k] + c[:-k, :-k]
    fill = box(total) / np.maximum(box(count), 1e-9)[..., None]
    out = np.where(solid[..., None], fill, rgb)
    out = np.where(edge[..., None], grey_dilate(pixels[..., :3], width).astype(np.float64), out)
    if os.environ.get("EXPANDED_GARAGE_CABIN_BADGE_DETAIL") != "off":
        # A logo with a picture inside (AST_Vanquish_01 steering wings: luminance std 23 inside the rim) keeps its
        # atlas RGB; filled with the pad colour it read as an empty wing outline (owner). Flat logos (BMW 0.7-1.1,
        # the visual-57 RUF horn pad) keep the outline.
        from scipy import ndimage
        labels, count = ndimage.label(solid)
        if count:
            inner = solid & ~edge
            lum = rgb @ np.array([0.299, 0.587, 0.114])
            index = np.arange(1, count + 1)
            sizes = ndimage.sum(inner, labels, index)
            mean = ndimage.sum(lum * inner, labels, index) / np.maximum(sizes, 1)
            square = ndimage.sum(lum * lum * inner, labels, index) / np.maximum(sizes, 1)
            std = np.sqrt(np.maximum(square - mean * mean, 0))
            detailed = np.r_[False, (sizes > 20) & (std > BADGE_DETAIL_STD)]
            out = np.where(detailed[labels][..., None], rgb, out)
    return np.clip(np.rint(out), 0, 255).astype(np.uint8)


def badge_edge(alpha, width=BADGE_EDGE_TEXELS):
    """Opaque (255) on the texels of the alpha shape within `width` of its boundary, 0 elsewhere."""
    solid = alpha >= 128
    inner = solid.copy()
    for _ in range(width):
        padded = np.pad(inner, 1, mode="edge")
        inner = (padded[1:-1, 1:-1] & padded[:-2, 1:-1] & padded[2:, 1:-1]
                 & padded[1:-1, :-2] & padded[1:-1, 2:])
    return np.where(solid & ~inner, 255, 0).astype(np.uint8)


def _block(library, member, values, textures):
    from .fh4 import library_mtpr
    body, version = library_mtpr(library, member + ".materialbin")
    patched = fh4_mtpr.patch(body, values, version)
    return tuple(version), fh4_mtpr.set_textures(patched, textures, version)


def badge_parameters(library, diffuse, opacity, gloss=STICKER_GLOSS):
    return _block(library, EXTERIOR_STICKER, {
        "CH1DiffColTextureSwitchBool": 1, "CH1OpacityMaskSwitchBool": 1,
        "DiffuseColorGroupColorParam": (1.,1.,1.,1.), "GlossA_floatVal": gloss},
        {DIFFUSE:diffuse, OPACITY:opacity})


def race_livery_block(library, diffuse):
    """The native PEU_207Super2000_07 hoodLivery_a carpaint_livery parameters (one record: the livery diffuse)
    on our atlas. The library defaults plus a mask (live-dash-01) never showed in game (owner)."""
    from zipfile import ZipFile
    from .fh4 import previous_readers

    donor = library.parent.parent / "PEU_207Super2000_07.zip"
    with ZipFile(donor) as archive:
        path = next(n for n in archive.namelist() if n.casefold() == "scene/exterior/hood/hoodlivery_a.modelbin")
        data = archive.read(path)
    _, geometry = previous_readers()
    matt = next(b for b in geometry.blobs(data) if b["tag"] == "MatI" and b["name"] == "carpaint_livery")
    inner = data[matt["offset"]:matt["offset"] + matt["size"]]
    parameter = next(b for b in geometry.blobs(inner) if b["tag"] == "MTPR")
    block = inner[parameter["offset"]:parameter["offset"] + parameter["size"]]
    return tuple(parameter["version"]), fh4_mtpr.set_textures(block, {LIVERY_DIFFUSE: diffuse}, parameter["version"])


def stripe_block(library, opacity):
    """Take the native 2005 Ford GT stripe's render parameters and bind the GTX1 mask."""
    from zipfile import ZipFile
    from .fh4 import modelbin_materials, previous_readers

    donor = library.parent.parent / "for_gt_05.zip"
    with ZipFile(donor) as archive:
        path = next(n for n in archive.namelist() if n.casefold() == "scene/exterior/hood/hoodlivery_a.modelbin")
        data = archive.read(path)
    _, geometry = previous_readers()
    if ("carpaint_livery_stripe", STRIPE_PAINT + ".materialbin") not in modelbin_materials(data):
        raise ValueError("The native Ford GT stripe no longer matches the checked library binding")
    matt = next(b for b in geometry.blobs(data) if b["tag"] == "MatI" and b["name"] == "carpaint_livery_stripe")
    inner = data[matt["offset"]:matt["offset"] + matt["size"]]
    parameter = next(b for b in geometry.blobs(inner) if b["tag"] == "MTPR")
    block = inner[parameter["offset"]:parameter["offset"] + parameter["size"]]
    # The donor's existing texture record is the hood stripe opacity swatch.
    return tuple(parameter["version"]), fh4_mtpr.set_textures(block, {0xDDB62493: opacity}, parameter["version"])


def lens_tints(grouped, textures):
    """{(kind, component, label): linear tint} from the lamp atlas texels under the lens triangles."""
    tints = {}
    for kind, components in grouped.items():
        for component, draws in components.items():
            for label in {d.source_material.casefold() for d in draws} & TINTED_LENSES:
                if atlas_source(label, kind, component) != "lights":
                    continue
                chosen = [d for d in draws if d.source_material.casefold() == label]
                finest = min(d.lod for d in chosen)
                pixels = textures.pixels(ATLASES["lights"][0 if finest == 0 else 1])
                if pixels is None:
                    continue
                height, width = pixels.shape[:2]
                total, weight = np.zeros(3), 0.0
                for d in chosen:
                    if d.lod != finest:
                        continue
                    centres = d.uv0[d.indices].mean(axis=1)
                    p = d.positions[d.indices]
                    area = np.linalg.norm(np.cross(p[:, 1] - p[:, 0], p[:, 2] - p[:, 0]), axis=1) / 2
                    xs = np.clip((centres[:, 0] % 1) * width, 0, width - 1).astype(int)
                    ys = np.clip((centres[:, 1] % 1) * height, 0, height - 1).astype(int)
                    linear = (pixels[ys, xs, :3].astype(float) / 255) ** 2.2
                    total += (linear * area[:, None]).sum(axis=0)
                    weight += area.sum()
                if weight > 0 and total.max() > 1e-6:
                    colour = total / weight
                    tints[(kind, component.casefold(), label)] = tuple(float(round(c, 4)) for c in
                                                                      colour * (lens_peak(label) / colour.max()))
    return tints


# FM4 rim techniques multiply the wheel atlas texel by PaintScale (Shared.zip ShaderSettings/Normal.xml: rim 0.75,
# outer_rim 1.0), overridden by the wheel archive's shadersettings.xml (SX4: rim 0.5). Unscaled the rims read pure
# white next to FM4's grey (owner, visual-51). Same mechanism as the cockpit texel scales (fh4.cockpit_texel_scales).
WHEEL_PAINT_SCALE = {"rim": 0.75, "outer_rim": 1.0, "wheel_emblem": 1.0}


# sRGB median of the rim face after PaintScale. 138 (the Integra/SX4 level at PaintScale 0.75/0.5) still read
# white in game (owner, fleet-ao-03..06), but that was the badge shader's metallic reflection; on the dielectric
# rim (fh4_material_contract.WHEEL_ATLAS) the texture sets the tone again, at the Integra/SX4 level.
RIM_LEVEL = float(os.environ.get("EXPANDED_GARAGE_RIM_LEVEL_VALUE", "138"))


def rim_level_scale(pixels, grouped, name="rim", far=False):
    """Linear PaintScale that brings the median atlas texel under the rim face down to RIM_LEVEL. FM4 tints rims
    with a rim paint we do not carry; the Prius and RUF atlases are lighter (median 211, 198 against 155) and at
    0.75 the face came out white instead of silver (owner). Never brightens. EXPANDED_GARAGE_RIM_LEVEL=off."""
    if pixels is None or os.environ.get("EXPANDED_GARAGE_RIM_LEVEL") == "off":
        return 1.0
    # The draws of this material at the LODs that sample `pixels` (LOD0 atlas or the far one); the RUF lip
    # (outer_rim) samples a white atlas patch (201) where the other cars' lips are dark.
    uv = [d.uv0 for draws in grouped.get("wheel", {}).values() for d in draws
          if d.source_material.casefold() == name and (d.lod > 0) == far]
    if not uv:
        return 1.0
    uv = np.concatenate(uv) % 1
    height, width = pixels.shape[:2]
    rgb = pixels[np.clip((uv[:, 1] * height).astype(int), 0, height - 1),
                 np.clip((uv[:, 0] * width).astype(int), 0, width - 1), :3].astype(np.float32)
    median = float(np.median(rgb @ np.array([0.299, 0.587, 0.114], np.float32)))
    return 1.0 if median <= RIM_LEVEL else (RIM_LEVEL / median) ** 2.2


def srgb_to_linear(srgb):
    return np.where(srgb <= 0.04045, srgb / 12.92, ((srgb + 0.055) / 1.055) ** 2.4)


def rim_logo_mask(pixels):
    """bool mask of the FM4 wheel atlas texels that carry their own colour rather than rim shading: coloured
    (Integra red H) or sharply brighter than their surroundings (Suzuki/Toyota chrome emblems), closed by a
    3-texel window, small enclosed holes (letter interiors, under 3% of the atlas) filled. Dark detail (RUF
    letters, panel gaps) is shading and darkens any paint."""
    from PIL import Image, ImageFilter
    from scipy import ndimage
    rgb = pixels[..., :3].astype(np.float32)
    chroma = rgb.max(-1) - rgb.min(-1)
    lum = rgb @ np.array([0.299, 0.587, 0.114], np.float32)
    blur = np.asarray(Image.fromarray(np.clip(lum, 0, 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(6)),
                      np.float32)
    bright = lum - blur > 30
    if os.environ.get("EXPANDED_GARAGE_RIM_LOGO_LINES", "off") == "off":
        # Thin bright lines (the 1-2 texel highlight between the Integra cap and its dark groove) are shading
        # edges, not emblems: an opening drops them from the brightness test; coloured logos stay whole.
        bright = np.asarray(Image.fromarray(bright.astype(np.uint8) * 255).filter(ImageFilter.MinFilter(5))
                            .filter(ImageFilter.MaxFilter(5))) > 0
    mask = (chroma > 40) | bright
    image = Image.fromarray(mask.astype(np.uint8) * 255).filter(ImageFilter.MaxFilter(3)).filter(ImageFilter.MinFilter(3))
    mask = np.asarray(image) > 0
    holes, count = ndimage.label(ndimage.binary_fill_holes(mask) & ~mask)
    if count:
        sizes = ndimage.sum(np.ones_like(mask), holes, range(1, count + 1))
        mask |= np.isin(holes, 1 + np.flatnonzero(sizes < 0.03 * mask.size))
    return mask


def rim_logo_cover(pixels, base):
    """(alpha 0..1, RGB) of the FM4 rim logos with clean edges. Coloured logos (Integra red H): each logo takes
    the median colour of its saturated core, and its edge texels (red blended with the light cap) an alpha from
    their saturation against the core's, so no cap-grey fringe stays opaque over the paint. Bright uncoloured
    emblems (Suzuki/Toyota chrome) keep the binary mask, away from coloured logos and without 1-4 texel lines."""
    from PIL import Image, ImageFilter
    from scipy import ndimage
    rgb = pixels[..., :3].astype(np.float32)
    chroma = rgb.max(-1) - rgb.min(-1)
    lum = rgb @ np.array([0.299, 0.587, 0.114], np.float32)
    alpha = np.zeros(chroma.shape, np.float32)
    colour = rgb.copy()
    core = ndimage.binary_erosion(chroma > 60)
    labels, count = ndimage.label(core)
    if count:
        near = ndimage.distance_transform_edt(labels == 0, return_distances=False, return_indices=True)
        owner = labels[near[0], near[1]]
        region = ndimage.binary_dilation(core, iterations=3)
        for i in range(1, count + 1):
            texels = labels == i
            if texels.sum() < 12:
                continue
            mine = region & (owner == i)
            colour[mine] = np.median(rgb[texels], axis=0)
            alpha[mine] = np.clip(chroma[mine] / max(float(np.median(chroma[texels])), 1.0), 0, 1)
    # Brighter than the rim level itself (`base`, sRGB luminance), not just than the neighbourhood: the rim texels
    # around dark letters and hexagons (RUF, SX4) are brighter than their blurred surroundings but are rim.
    bright = (lum > base + 25) & ~ndimage.binary_dilation(chroma > 25, iterations=4)
    image = (Image.fromarray(bright.astype(np.uint8) * 255).filter(ImageFilter.MinFilter(5)).filter(ImageFilter.MaxFilter(5))
             .filter(ImageFilter.MaxFilter(3)).filter(ImageFilter.MinFilter(3)))
    bright = np.asarray(image) > 0
    holes, count = ndimage.label(ndimage.binary_fill_holes(bright) & ~bright)
    if count:
        sizes = ndimage.sum(np.ones_like(bright), holes, range(1, count + 1))
        bright |= np.isin(holes, 1 + np.flatnonzero(sizes < 0.03 * bright.size))
    alpha = np.where(bright, 1.0, alpha)
    colour = np.where(bright[..., None], rgb, colour)
    return alpha, colour


def solidity(mask):
    """Area of `mask` over the area of its convex hull."""
    from scipy.spatial import ConvexHull
    ys, xs = np.nonzero(mask)
    if len(xs) < 10:
        return 0.0
    try:
        hull = ConvexHull(np.c_[xs, ys])
    except Exception:
        return 0.0
    return float(len(xs) / max(hull.volume, 1.0))


def cap_disc(mask):
    """A round centre cap: near-square box filled like a disc (pi/4), convex, under 30% of the atlas."""
    ys, xs = np.nonzero(mask)
    if not len(xs):
        return False
    w, h = int(np.ptp(xs)) + 1, int(np.ptp(ys)) + 1
    fill = len(xs) / (w * h)
    return (0.85 < w / h < 1.18 and 0.7 < fill < 0.86 and len(xs) < 0.3 * mask.size
            and solidity(mask) > 0.85)


RIM_BASE_CHROMA = 40.0      # a rim this coloured over its used texels is painted that colour (gold, yellow, bronze)
RIM_SOLID_COVER = 0.6       # a logo layer over this share of the rim's surface took the rim for a logo
RIM_BASE_SHARE = 0.5        # a patch holding this share of the rim's own surface is the rim, not a logo on it


def rim_texels(draws, shape):
    """Area of the draws' surface (normalised to 1) on every texel of an atlas of `shape`. By area, not by triangle: a
    round cap emblem is a dense fan on a hand's width, the spokes a few long triangles (ALF_8CSpider_10)."""
    height, width = shape[:2]
    out = np.zeros((height, width), np.float64)
    for d in draws:
        tris = d.positions[d.indices].astype(np.float64)
        area = np.linalg.norm(np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0]), axis=1)
        uv = _lamp_uv(d) % 1                                       # every triangle once per sample, sample by sample
        np.add.at(out, (np.clip((uv[:, 1] * height).astype(int), 0, height - 1),
                        np.clip((uv[:, 0] * width).astype(int), 0, width - 1)), np.tile(area, len(uv) // len(area)))
    return out / max(out.sum(), 1e-12)


def rim_base_colour(pixels, used):
    """sRGB (0..255) of the rim's own paint: the fullest 24-level colour bin of its surface (rim_texels), averaged."""
    where = used > 0
    if not where.any():
        return None
    rgb, weight = pixels[where][:, :3].astype(np.float64), used[where]
    # Baked shading spreads one paint over several bins: a rim mostly coloured is judged by its coloured surface
    # (POR_23_911GT3RSR_04: gold spokes in four bins, the grey hub in one).
    coloured = rgb.max(axis=1) - rgb.min(axis=1) > RIM_BASE_CHROMA
    if weight[coloured].sum() > weight.sum() / 2:
        rgb, weight = rgb[coloured], weight[coloured]
    bins = (rgb // 24).astype(np.int64)
    code = bins[:, 0] * 121 + bins[:, 1] * 11 + bins[:, 2]
    best = code == np.bincount(code, weights=weight).argmax()
    return np.average(rgb[best], axis=0, weights=weight[best]).astype(np.float32)


def rim_logo_blobs(pixels, base, used=None):
    """(alpha 0..1, RGB) of the rim logos as whole emblems with their own texel colours (rim-ab-05). A logo is a
    compact patch of fine detail: texels off their 3-texel neighbourhood or coloured, closed by 7 texels, holes
    filled, opened by 5 so 1-4 texel shading lines (NSX spoke highlights) and smooth baked gradients (the X6 M spoke
    face) stay rim. Inside a patch, alpha grows with the texel's distance from the rim around it (median of a
    4-texel ring outside the patch) and the colour is un-blended from that rim, so multi-coloured emblems (BMW
    roundel, Alfa badge, M stripes, the carbon VOLK cap) keep every colour. Light uncoloured texels reachable from
    outside the patch without crossing dark or coloured ones (the white sticker rim round VOLK/RAYS) stay paint;
    enclosed ones (BMW letters and quarters) stay logo.

    `used` (rim_texels): the rim's surface on the atlas. Colour is judged against their paint: on a gold rim every texel is
    coloured, the closed patch was the whole atlas, and the layer covered the rim solid, AO and player paint with it
    (SUB_ImprezaTommyKairaM20b_98 alpha 1 everywhere; 16 coloured rims of the fleet over 78 %). A patch without a ring of
    rim around it, or holding most of the rim's surface, is the rim."""
    if used is not None:
        # The plain mask is right wherever it leaves the rim to the paint; second-guessing it there broke the BBS
        # lettering of POR_80_GT3RSR_07 and MIT_LancerEvoIXGT_06.
        plain = rim_logo_blobs(pixels, base)
        if not used.any() or (plain[0] * used).sum() <= RIM_SOLID_COVER * used.sum():
            return plain
    from PIL import Image, ImageFilter
    from scipy import ndimage
    rgb = pixels[..., :3].astype(np.float32)
    lum = rgb @ np.array([0.299, 0.587, 0.114], np.float32)
    paint = rim_base_colour(pixels, used) if used is not None and used.any() else None
    if paint is not None and paint.max() - paint.min() > RIM_BASE_CHROMA:
        # What differs from the paint's own hue at this brightness: its baked shading runs along paint * k.
        tint = rgb - paint * (lum / max(float(paint @ np.array([0.299, 0.587, 0.114])), 1.0))[..., None]
        chroma = tint.max(-1) - tint.min(-1)
    else:
        chroma = rgb.max(-1) - rgb.min(-1)
    blur = np.stack([ndimage.uniform_filter(rgb[..., c], 3) for c in range(3)], -1)
    detail = (np.linalg.norm(rgb - blur, axis=-1) > 18) | (chroma > 50)

    def morph(mask, size, op):
        return np.asarray(Image.fromarray(mask.astype(np.uint8) * 255).filter(op(size))) > 0
    patch = morph(morph(detail, 7, ImageFilter.MaxFilter), 7, ImageFilter.MinFilter)
    patch = ndimage.binary_fill_holes(patch)
    patch = morph(morph(patch, 5, ImageFilter.MinFilter), 5, ImageFilter.MaxFilter)
    alpha = np.zeros(lum.shape, np.float32)
    colour = rgb.copy()
    def is_rim(mine):
        ring = ndimage.binary_dilation(mine, iterations=4) & ~mine
        return not ring.any() or used[mine].sum() > RIM_BASE_SHARE
    labels, count = ndimage.label(patch)
    pieces = [labels == i for i in range(1, count + 1)]
    if used is not None:
        for whole in [m for m in pieces if is_rim(m)]:
            # The emblems inside a patch that is the rim: strong detail only, closed by 3 texels, no holes filled
            # across the rim's own openings.
            pieces = [m for m in pieces if m is not whole]
            strict = whole & ((np.linalg.norm(rgb - blur, axis=-1) > 36) | (chroma > 50))
            strict = morph(morph(strict, 3, ImageFilter.MaxFilter), 3, ImageFilter.MinFilter)
            strict = morph(morph(strict, 5, ImageFilter.MinFilter), 5, ImageFilter.MaxFilter) & whole
            patch = (patch & ~whole) | strict
            inner, found = ndimage.label(strict)
            pieces += [m for m in (inner == i for i in range(1, found + 1)) if not is_rim(m)]
    for mine in pieces:
        # Thinner than ~10 texels everywhere: a shading band (highlight beside its shadow), not an emblem.
        if mine.sum() < 60 or ndimage.distance_transform_edt(mine).max() < 5:
            continue
        ring = ndimage.binary_dilation(mine, iterations=4) & ~patch
        bg = np.median(rgb[ring], axis=0) if ring.any() else np.full(3, base, np.float32)
        bg_lum = float(bg @ np.array([0.299, 0.587, 0.114], np.float32))
        strong = mine & ((lum < bg_lum - 40) | (chroma > 40))
        light = mine & (lum > bg_lum + 40) & (chroma <= 40)
        if (os.environ.get("EXPANDED_GARAGE_RIM_LIGHT_LOGO") != "off" and light.sum() > 0.15 * mine.sum()
                and (mine & (chroma > 40)).sum() > 0.01 * mine.sum() and cap_disc(mine)):
            # An emblem with large light parts well above its ground (AST_Virage_12: white wings on a silver cap):
            # open to the rim through the cap, they were dropped and only the green lettering stayed (owner; FH1
            # shows the whole cap). The patch is drawn as the atlas has it, cap and all.
            alpha[mine] = 1.0
            colour[mine] = rgb[mine]
            continue
        # Components of the not-strong texels; those touching the outside of the patch are open to the rim.
        open_labels, _ = ndimage.label(~strong)
        outside = np.unique(open_labels[ring | ~ndimage.binary_dilation(mine, iterations=1)])
        exterior = mine & ~strong & np.isin(open_labels, outside[outside > 0])
        diff = np.linalg.norm(rgb - bg, axis=-1)
        a = np.clip((diff - 12) / 40, 0, 1)
        # Uncoloured texels that are not dark: logo only in enclosed islands that are a minor part of their emblem
        # (BMW letters, quarters and silver ring, the M letter: under 40% of the patch); a pad filling most of it
        # (the cap round the Integra H, the SX4 disc) is rim with baked shading. Both sit only 0-20 levels off the
        # rim, so the share decides.
        pads = mine & ~strong & ~exterior
        if pads.any():
            sizes = np.bincount(open_labels[pads])
            big = np.flatnonzero(sizes > 0.4 * mine.sum())
            exterior |= pads & np.isin(open_labels, big)
        a[exterior] = 0
        alpha[mine] = a[mine]
        fg = bg + (rgb - bg) / np.maximum(a, 1e-3)[..., None]
        colour[mine] = np.clip(fg[mine], 0, 255)
    return alpha, colour


def rim_paint_layer(pixels, base, scale, used=None):
    """RGBA layer over the rim paint (carpaint_standard livery blend: paint x (1 - alpha) + layer). Shading:
    black with alpha 1 - texel/rim level in linear light, so any paint (the FM4 stock colour or the player's)
    is darkened as the FM4 atlas darkens the rim; texels at or above the level leave the paint. Logos
    (rim_logo_mask): the atlas colour times PaintScale, opaque. `base`: sRGB luminance of the rim level."""
    rgb = pixels[..., :3].astype(np.float32) / 255
    lum = srgb_to_linear(rgb @ np.array([0.299, 0.587, 0.114], np.float32))
    level = float(srgb_to_linear(np.float32(base / 255)))
    shade = np.clip(1 - lum / max(level, 1e-4), 0, 1)
    if os.environ.get("EXPANDED_GARAGE_RIM_LAYER_SHADE") == "off":
        shade = np.zeros_like(shade)   # logos only: the paint (stock or the player's) stays clean
    elif os.environ.get("EXPANDED_GARAGE_RIM_LAYER_SHADE", "dark") == "dark":
        # Only the deep detail (grooves, gaps, dark emblem grounds: under ~40% of the rim level) darkens the
        # paint; the soft baked gradients that read as unpainted patches under the player's paint are dropped.
        t = np.clip((shade - 0.5) / 0.3, 0, 1)
        shade = shade * t * t * (3 - 2 * t)
    out = np.zeros(pixels.shape[:2] + (4,), np.uint8)
    if os.environ.get("EXPANDED_GARAGE_RIM_LOGO_LINES", "off") == "off":
        # Soft-edged logos (rim_logo_cover): premultiplied over black shading, alpha = logo + shade outside it.
        if os.environ.get("EXPANDED_GARAGE_RIM_LOGO", "blobs") == "ab04":
            cover, logo_rgb = rim_logo_cover(pixels, base)
        else:
            cover, logo_rgb = rim_logo_blobs(pixels, base, used)
        colour = srgb_to_linear(logo_rgb / 255) * scale
        out[..., :3] = np.round(255 * np.clip(colour * cover[..., None], 0, 1) ** (1 / 2.2))
        out[..., 3] = np.round(255 * (cover + (1 - cover) * shade))
        return out
    logo = rim_logo_mask(pixels)
    colour = srgb_to_linear(rgb) * scale
    out[..., :3] = np.where(logo[..., None], np.round(255 * np.clip(colour, 0, 1) ** (1 / 2.2)), 0)
    out[..., 3] = np.round(255 * np.where(logo, 1.0, shade))
    return out


def rim_median_srgb(pixels, grouped, name, far):
    """Per-channel median sRGB (0..1) of the atlas texels under the draws of material `name`."""
    if pixels is None:
        return None
    uv = [d.uv0 for draws in grouped.get("wheel", {}).values() for d in draws
          if d.source_material.casefold() == name and (d.lod > 0) == far]
    if not uv:
        uv = [d.uv0 for draws in grouped.get("wheel", {}).values() for d in draws
              if d.source_material.casefold() == name]
    if not uv:
        return None
    uv = np.concatenate(uv) % 1
    height, width = pixels.shape[:2]
    rgb = pixels[np.clip((uv[:, 1] * height).astype(int), 0, height - 1),
                 np.clip((uv[:, 0] * width).astype(int), 0, width - 1), :3].astype(np.float32) / 255
    # EXPANDED_GARAGE_RIM_LEVEL=p<N>: the N-th percentile, the rim's unshaded level (the median sits in the baked
    # shading: Integra 0.33 linear against 0.63 on its spokes; native FH4 Acura preset 0.41 after PaintScale).
    level = os.environ.get("EXPANDED_GARAGE_RIM_LEVEL", "p80")
    if level.startswith("p"):
        return np.percentile(rgb, float(level[1:]), axis=0)
    return np.median(rgb, axis=0)


def rim_paint_colour(pixels, grouped, name, far, scale):
    """Linear RGB of the FM4 rim: per-channel median sRGB atlas texel under the rim draws, linearised, times
    PaintScale (FM4 multiplies the texel by it). Integra 0.24 (native FH4 Integra lightgrey preset 0.41),
    SX4 at PaintScale 0.5 darker. EXPANDED_GARAGE_RIM_PAINT_GAIN scales the result."""
    srgb = rim_median_srgb(pixels, grouped, name, far)
    if srgb is None:
        return None
    linear = srgb_to_linear(srgb)
    gain = float(os.environ.get("EXPANDED_GARAGE_RIM_PAINT_GAIN", "1"))
    return tuple(float(min(1.0, c * scale * gain)) for c in linear) + (1.0,)


def wheel_paint_scales(root, ir):
    import re
    scales = dict(WHEEL_PAINT_SCALE)
    # Tire/Normal.xml, rim_bump_metal. Local wheel settings still win.
    scales["rim_bump_metal"] = 0.5
    for member in ir.get("raw_members", ()):
        name = member["name"].casefold()
        if name.startswith("media/wheels/") and name.endswith("/shadersettings.xml"):
            text = (root / "blobs" / member["provenance"]["asset"]).read_bytes().decode("utf-8", "replace")
            for technique in list(scales):
                section = re.search(rf"<\s*{technique}\s*>(.*?)<\s*/\s*{technique}\s*>", text, re.S | re.I)
                value = section and re.search(r'<\s*PaintScale\s+value\s*=\s*"([^"]+)"', section.group(1))
                if value and np.isfinite(float(value.group(1))):
                    scales[technique] = float(value.group(1))
    return scales


def cabin_badge_scale(root, ir):
    """FM4 `cockpit_badge` texel scale (linear; shared Normal.xml 0.5, the car's ShaderSettings.xml first), as the
    other cabin classes get it in fh4.cockpit_atlas_parameters. Unscaled, the AST_Vanquish_01 horn-pad wings (atlas
    fill 95, pad 98 under bump_plastic x 0.3) rendered three times the pad's brightness: a grey filled badge where
    FM4 shows light strokes on the dark pad (owner, fix-07). EXPANDED_GARAGE_CABIN_BADGE_SCALE=off: 1."""
    if os.environ.get("EXPANDED_GARAGE_CABIN_BADGE_SCALE") == "off":
        return 1.0
    from .fh4 import cockpit_texel_scales, raw_member
    return min(1.0, max(0.0, cockpit_texel_scales(raw_member(root, ir, "/shadersettings.xml"),
                                                     ir["vehicle"].get("source_game", "fm4")).get("badge", 1.0)))


def parameters(root, ir, alias, library, grouped):
    """(car-wide {(MatI name, library member): (version, MTPR)}, {(kind, component): {...}} per-component
    lens tints, {archive member: swatchbin}) for every surface bound to an FM4 source texture."""
    if library is None or os.environ.get("EXPANDED_GARAGE_SOURCE_ATLAS") == "off":
        return {}, {}, {}
    textures = Textures(root, ir, alias)
    fm4 = ir["vehicle"]["source_game"] == "fm4"
    from .fh4_presentation import texconv
    reflectors = (fm4 and os.environ.get("EXPANDED_GARAGE_FM4_OPTICS") == "reflectors" and texconv() is not None
                  and os.environ.get("EXPANDED_GARAGE_LAMP_TEXTURE") != "off")
    carbon_mode = os.environ.get("EXPANDED_GARAGE_FM4_CARBON")
    aero = fm4 and carbon_mode in ("weave", "source")
    matte = fm4 and os.environ.get("EXPANDED_GARAGE_FM4_BUMPER_PLASTIC") == "matte"
    settings = finish_settings(root, ir) if reflectors or matte else None
    wanted = set()
    for kind, components in grouped.items():
        for component, draws in components.items():
            for d in draws:
                source = atlas_source(d.source_material, kind, component)
                if source is not None:
                    wanted.add((d.source_material, d.target_material, source, d.lod > 0))
    wheel_scales = wheel_paint_scales(root, ir)
    reflector = reflector_template(library) if reflectors else None
    out = {}
    for label, member, source, far in sorted(wanted):
        name = label.casefold()
        library_member = member[:-len(".materialbin")]
        if source in ATLASES:
            suffix = ATLASES[source][1 if far else 0]
            if textures.pixels(suffix) is None:
                suffix = ATLASES[source][0 if far else 1]   # the other LOD's atlas (FM2: wheel.xds only)
            if textures.pixels(suffix) is None and source == "cabin_badge":
                # FM2 has no interior atlas: its cabin art is on nodamage.xds. Without it the FOR_FocusSportSVT_03
                # windscreen banner (a cabin badge) drew the sticker's missing-texture purple (owner, 2026-12-13).
                suffix = next((s for s in ATLASES["body"][::(-1 if far else 1)] if textures.pixels(s) is not None),
                              suffix)
        else:
            suffix = GRILLE_SOURCES[source]
            if textures.pixels(suffix) is None and suffix.endswith("_alpha.xds"):
                suffix = suffix.replace("_alpha.xds", ".xds")   # FM2 shared/grille1.xds
        scale = wheel_scales.get(name, 1.0) if source == "wheel" else 1.0
        key = (far_name(label) if far else label, member)
        if name in RIM_LAYERS:
            # The rim layer model (fh4.rim_layer_overlays) over the painted rim: shading and logos of the FM4
            # atlas against the level of the rim it covers, on the exterior sticker.
            rim = RIM_LAYERS[name]
            pixels = textures.pixels(suffix)
            median = rim_median_srgb(pixels, grouped, rim, far)
            if median is None:
                continue
            rim_scale = wheel_scales.get(rim, 1.0)
            level = float(median @ np.array([0.299, 0.587, 0.114]) * 255)
            used = None
            if os.environ.get("EXPANDED_GARAGE_RIM_LOGO_BASE") != "off":
                own = [d for draws in grouped.get("wheel", {}).values() for d in draws
                       if d.source_material.casefold() == rim and len(d.indices)]
                own = [d for d in own if (d.lod > 0) == far] or own
                used = rim, rim_texels(own, pixels.shape)
            diffuse = textures.swatch(suffix, "rimlayer", rim_scale, base=level, used=used)
            opacity = textures.swatch(suffix, "rimlayeralpha", rim_scale, base=level, used=used)
            out[key] = badge_parameters(library, diffuse, opacity, RIM_LAYER_GLOSS)
            continue
        if (source == "wheel" and name == "rim_bump_metal"
                and os.environ.get("EXPANDED_GARAGE_BUMP_PAINT") != "off"
                and RIM_AB.get("rim", (None, None)) == (library_member, "colour")):
            # The contract aliases this technique to rim. Keep its own UV island
            # for colour extraction rather than pooling it with the spokes.
            paint_name = "rim"
        else:
            paint_name = name
        if source == "wheel" and paint_name in RIM_AB:
            # A/B: no MatI parameters (native) or only the FM4 base colour.
            if RIM_AB[paint_name][1] == "none":
                continue
            from .fh4 import library_mtpr
            body, version = library_mtpr(library, member)
            colour = rim_paint_colour(textures.pixels(suffix), grouped, name, far, scale)
            if colour is None:
                continue
            records, trailer = fh4_mtpr.parse(body, version)
            only = fh4_mtpr.build([r for r in records if r[0] == RIM_PAINT_COLOR], trailer, version)
            out[key] = (tuple(version), fh4_mtpr.patch(only, {RIM_PAINT_COLOR: colour}, version))
            continue
        if library_member == RIM_PAINT:
            # Paint colour: the FM4 rim level (the player's rim paint replaces it), solid finish; the atlas rides
            # over it as the rim layer model. EXPANDED_GARAGE_RIM_PAINT_TEXTURE=opaque: fleet-ao-09 (the atlas
            # as the paint's diffuse, which replaced the paint colour).
            from .fh4 import library_mtpr
            body, version = library_mtpr(library, member)
            colour = rim_paint_colour(textures.pixels(suffix), grouped, name, far, scale)
            if colour is None:
                continue
            if os.environ.get("EXPANDED_GARAGE_RIM_PAINT_TEXTURE") == "opaque":
                block = fh4_mtpr.patch(body, {RIM_PAINT_COLOR: (1.0, 1.0, 1.0, 1.0), RIM_PAINT_TEXTURE_SWITCH: 1}, version)
                out[key] = (tuple(version), fh4_mtpr.set_textures(
                    block, {RIM_PAINT_DIFFUSE: textures.swatch(suffix, "diff", scale)}, version))
            else:
                out[key] = (tuple(version), fh4_mtpr.patch(body, {RIM_PAINT_COLOR: colour, **RIM_SOLID_FINISH}, version))
            continue
        if source == "wheel" and name in ("rim", "outer_rim"):
            scale = min(scale, rim_level_scale(textures.pixels(suffix), grouped, name, far))
        if library_member == STRIPE_PAINT and name in ("race_livery", "race_livery_badge"):
            # Body shells: the opaque atlas. Decal stickers: the atlas cut by its alpha.
            diffuse = textures.swatch(suffix, "diff" if name == "race_livery" else "livery",
                                       livery=os.environ.get("EXPANDED_GARAGE_LIVERY_FOLDER") != "exterior")
            if diffuse:
                out[key] = race_livery_block(library, diffuse)
            continue
        if library_member == STRIPE_PAINT:
            opacity = textures.swatch(suffix, "opac" if textures.varying(suffix) is None else "opac_vary")
            if opacity:
                out[key] = stripe_block(library, opacity)
            continue
        # Cabin logos take the atlas colour like FM4's cockpit_badge (texel x PaintScale, cut by the alpha). The
        # 'outline' fill (visual-57) only with the old opaque binding: it emptied flat logos, the GUM_ApolloS_10
        # white griffon became a dark shape with a light rim and the black button symbols vanished
        # (fh4-badge-research).
        outline = source == "cabin_badge" and os.environ.get("EXPANDED_GARAGE_CABIN_BADGE") == "outline"
        diffuse = textures.swatch(suffix, "outline" if outline else "diff", scale)
        if diffuse is None:
            continue
        if library_member == EXTERIOR_ATLAS_PLASTIC:
            gloss = (WHEEL_ATLAS_GLOSS if source == "wheel" and name in WHEEL_ATLAS_SURFACES else
                     SHARED_FRAME_GLOSS if source in ("bumper_frame", "grille1", "grille2") else ATLAS_PLASTIC_GLOSS.get(name) or BRAKE_ATLAS_GLOSS.get(name, 0.5))
            out[key] = _block(library, library_member, {
                "CH1DiffColTextureSwitchBool": 1, "CH1NormalMapSwitchBool": 0, "CH1LocalAOSwitchBool": 0,
                "DiffuseColorGroupColorParam": (1.0, 1.0, 1.0, 1.0), "GlossA_floatVal": gloss}, {DIFFUSE: diffuse})
        elif library_member == EXTERIOR_STICKER and source == "cabin_badge":
            # Cut-out cabin logo (fh4_material_contract, fix-09): the atlas colour at the source badge texel scale,
            # the whole atlas alpha as mask.
            level = cabin_badge_scale(root, ir)
            out[key] = _block(library, library_member, {
                "CH1DiffColTextureSwitchBool": 1, "CH1OpacityMaskSwitchBool": 1,
                "DiffuseColorGroupColorParam": (level, level, level, 1.0), "GlossA_floatVal": CABIN_BADGE_GLOSS},
                {DIFFUSE: diffuse, OPACITY: textures.swatch(suffix, "opac")})
        elif library_member == EXTERIOR_STICKER and name == STRIPE_ART:
            # One atlas (FM2 decals, fh4 fm2 relabel): nothing varies, the whole alpha is the art.
            split = textures.varying(suffix) is not None
            if split and not fh4_stripe_masks.legacy():
                diffuse = textures.swatch(suffix, "art")
            mask_role = "opac_fixed" if split else "opac"
            if not split and ir["vehicle"]["source_game"] == "fm2" and not fh4_stripe_masks.legacy():
                mask_role = "opac_art"
            out[key] = badge_parameters(library, diffuse, textures.swatch(suffix, mask_role), STICKER_GLOSS)
        elif library_member == EXTERIOR_STICKER:
            out[key] = badge_parameters(library, diffuse, textures.swatch(suffix, "opac"), STICKER_GLOSS)
        elif library_member == COCKPIT_ATLAS_MATERIAL:
            out[key] = _block(library, library_member, {
                "CH1DiffColTextureSwitchBool": 1, "CH1NormalMapSwitchBool": 0, "CH1LocalAOSwitchBool": 0,
                "CH1OpacityMaskSwitchBool": 0, "DiffuseColorGroupColorParam": (1.0, 1.0, 1.0, 1.0),
                "GlossA_floatVal": CABIN_BADGE_GLOSS, "GlossB_floatVal": CABIN_BADGE_GLOSS,
                "DiffTintColorParam": (*(cabin_badge_scale(root, ir),) * 3, 1.0)}, {DIFFUSE: diffuse})
        elif library_member == GRILLE_MESH:
            out[key] = _block(library, library_member, {"CH1OpacityMaskSwitchBool": 1},
                              {OPACITY: textures.swatch(suffix, "opac")})
        elif library_member == EXTERIOR_ATLAS_MATERIAL:
            gloss = WHEEL_ATLAS_GLOSS if name in WHEEL_ATLAS_SURFACES and source == "wheel" else (
                EXTERIOR_ATLAS_GLOSS.get(name, 0.85))
            values = {"CH1DiffColTextureSwitchBool": 1, "CH1OpacityMaskSwitchBool": 0,
                      "DiffuseColorGroupColorParam": (1.0, 1.0, 1.0, 1.0), "GlossA_floatVal": gloss}
            out[key] = _block(library, library_member, values, {DIFFUSE: diffuse})
    per_component = {}
    if reflector or matte:
        reflector_member = EXTERIOR_ATLAS_MATERIAL + ".materialbin"
        plastic_member = EXTERIOR_ATLAS_PLASTIC + ".materialbin"
        for component, draws in grouped["exterior"].items():
            use_reflectors = reflector and detached_reflectors("exterior", component, draws)
            overrides = {}
            for label, member, far in {(d.source_material, d.target_material, d.lod > 0)
                                       for d in draws if not d.transparent}:
                key = (far_name(label) if far else label, member)
                if use_reflectors and member == reflector_member and label.casefold() in REFLECTORS:
                    override = reflector_parameters(textures, label, far, *reflector, settings)
                    if override is not None:
                        overrides[key] = override
                if matte and member == plastic_member and bumper_plastic(label, "exterior", component) and key in out:
                    version, block = out[key]
                    finish = source_finish(block, version, label, member, settings)
                    overrides[key] = matte_bumper_plastic(finish, version)
            if overrides:
                per_component["exterior", component.casefold()] = overrides
    if aero and any(d.target_material == CARBON_FLAT and not d.transparent and aero_carbon(
            d.source_material, "exterior", component) for component, draws in grouped["exterior"].items()
            for d in draws):
        carbon = carbon_normal_parameters(library, textures) if carbon_mode == "source" else carbon_parameters(library)
        for component, draws in grouped["exterior"].items():
            for draw in draws:
                if carbon and draw.target_material == CARBON_FLAT and not draw.transparent and aero_carbon(
                        draw.source_material, "exterior", component):
                    key = (draw.source_material, CARBON_FLAT)
                    per_component.setdefault(("exterior", component.casefold()), {})[key] = carbon
    from .fh4 import library_mtpr
    body, version = library_mtpr(library, "exterior_glass/gls_colored.materialbin")
    for (kind, component, label), tint in lens_tints(grouped, textures).items():
        block = fh4_mtpr.patch(body, {LENS_TINT: (*tint, 1.0)}, version)
        original = next(d.source_material for d in grouped[kind][next(k for k in grouped[kind] if k.casefold() == component)]
                        if d.source_material.casefold() == label)
        per_component.setdefault((kind, component), {})[(original, "exterior_glass/gls_colored.materialbin")] = (
            tuple(version), block)
    return out, per_component, textures.payloads





FRAME_LABELS = {"misc", "matte_colors", "frame"}
# Quadrants of UV0 (U < 0.5, V < 0.5), (U > 0.5, V < 0.5), (U < 0.5, V > 0.5), (U > 0.5, V > 0.5).
FRAME_COLOURS = {"exterior": ((200, 200, 200), (200, 0, 0), (200, 120, 0), (200, 200, 0)),
                 "cockpit": ((0, 0, 0), (0, 0, 200), (0, 200, 200), (0, 200, 0))}


def frame_quadrants(alias, grouped, car_parameters):
    """Diagnostic EXPANDED_GARAGE_DIAG_FRAME=quadrants: the window frame, pillar and mirror base surfaces of the
    exterior and of its cabin copies on two different four-colour pictures. The colour on screen says which copy is
    drawn and which quadrant its shader reads; the Cobalt frame samples U 0.55-0.67, V 0.39-0.40: red outside,
    blue on the cabin copy, yellow or green if V is upside down. Returns (per-component parameters, payloads)."""
    from .fh4 import lamp_glow_path
    from .fh4_presentation import swatch_bc7
    member = EXTERIOR_ATLAS_PLASTIC + ".materialbin"
    out, payloads = {}, {}
    for kind, colours in FRAME_COLOURS.items():
        image = np.full((256, 256, 4), 255, np.uint8)
        for i, colour in enumerate(colours):
            image[128 * (i // 2):128 * (i // 2) + 128, 128 * (i % 2):128 * (i % 2) + 128, :3] = colour
        path_member, path = lamp_glow_path(alias, f"diag_{kind}")
        payloads[path_member] = swatch_bc7(Path(path_member).stem, 256, 256, image.tobytes())
        for component, draws in grouped[kind].items():
            if kind == "cockpit" and not component.casefold().startswith(("a_pillar", "mirror")):
                continue
            for d in draws:
                if d.source_material.casefold() not in FRAME_LABELS or d.target_material != member:
                    continue
                for name in (d.source_material, far_name(d.source_material)):
                    entry = car_parameters.get((name, member))
                    if entry:
                        out.setdefault((kind, component.casefold()), {})[name, member] = (
                            entry[0], fh4_mtpr.set_textures(entry[1], {DIFFUSE: path}, tuple(entry[0])))
    return out, payloads


def uncovered_lamps(root, ir, alias, grouped, car_parameters):
    """{(kind, component): {(lamp MatI, lights_smooth_ch1): (version, MTPR)}}: red FM4 lamps no red lens covers
    take the lamp atlas colour on the diffuse path when off.

    FM4 lamp techniques draw the atlas colour (ALF_Mito_09 LED ring, tail_light_lod0: 133/0/1); the native lit
    reflector's metal path shows chrome when off, and only a red lens over it (detail_glass_red, most cars) made
    it red. The Mito ring sits behind a clear `glass` cover and read white (owner, 2026-12-08).
    The diffuse path drew them black in fix03 (Mito cells, Golf GTI '06 bowl) only because the red went to the
    metal-path field (fh4_model.LAMP_DIFFUSE_COLOR, fh4-tail-lamp-research); it is the default again (fix10).
    =tint keeps the metal path with the atlas colour as its specular colour; =off as fix04-fix09."""
    from . import fh4_model, fh4_mtpr
    from .fh4_material_contract import canonical
    mode = os.environ.get("EXPANDED_GARAGE_UNCOVERED_LAMPS", "diffuse")
    if mode not in ("diffuse", "tint") or os.environ.get("EXPANDED_GARAGE_LAMP_TEXTURE") == "off":
        return {}
    textures = Textures(root, ir, alias)
    red = {name for name, (_, colour) in fh4_model.LAMP_FUNCTIONS.items() if colour == fh4_model.RED}
    tints = lens_tints(grouped, textures)
    # Red in linear light is r far above g (amber 174/52/4 sRGB is still 0.05 g/r linear): amber lenses never cover.
    covered = {component for (kind, component, label), tint in tints.items()
               if kind == "exterior" and label != "detail_glass_amber" and tint[0] > 30 * max(tint[1], tint[2])}
    covered |= {c.casefold() for c, draws in grouped.get("exterior", {}).items()
                if any(d.source_material.casefold() in ("detail_glass_red", "red_glass") for d in draws)}
    out = {}
    member = fh4_model.LAMP_MATERIAL
    for component, draws in grouped.get("exterior", {}).items():
        key = component.casefold()
        if key.startswith("taillight"):
            side = key[len("taillight"):]
            if key in covered or f"glass{side}tl" in covered:
                continue
        elif os.environ.get("EXPANDED_GARAGE_UNCOVERED_STOPS") == "off" or key in covered:
            # High-mount stops sit in other parts (ALF_Mito_09: 170 tail_light_lod0 triangles in `trunk`).
            continue
        for far in (False, True):
            chosen = [d for d in draws if canonical(d.source_material) in red and (d.lod > 0) == far
                      and d.target_material.lower() == member]
            if not chosen:
                continue
            suffixes = ATLASES["lights"][::-1] if far else ATLASES["lights"]
            pixels = next((textures.pixels(s) for s in suffixes if textures.pixels(s) is not None), None)
            if pixels is None:
                continue
            height, width = pixels.shape[:2]
            uv = np.concatenate([d.uv0[d.indices].mean(axis=1) for d in chosen]) % 1
            texels = pixels[np.clip((uv[:, 1] * height).astype(int), 0, height - 1),
                            np.clip((uv[:, 0] * width).astype(int), 0, width - 1), :3].astype(float) / 255
            colour = (texels ** 2.2).mean(axis=0)
            if colour[0] < 0.02 or colour[0] < 2 * max(colour[1], colour[2]):
                continue
            for label in sorted({canonical(d.source_material) for d in chosen}):
                name = label + FAR if far else label
                entry = car_parameters.get((name, member)) or car_parameters.get((label, member))
                if entry is None:
                    continue
                version, block = entry
                rgba = (*(float(round(c, 4)) for c in colour), 1.0)
                values = ({fh4_model.LAMP_METAL_COLOR: rgba} if mode == "tint" else
                          {fh4_model.LAMP_USE_METAL: 0, fh4_model.LAMP_DIFFUSE_COLOR: rgba})
                out.setdefault(("exterior", key), {})[(name, member)] = (version, fh4_mtpr.patch(block, values, version))
    return out


LAMP_DETAIL_PILOTS = {"vw_golfgti_06", "alf_mito_09", "acu_42_nsx_02"}
LAMP_DETAIL_FUNCTIONS = {69, 1, 32, 48}   # tail/brake, reverse, FH1 tail lamp and rear fog
LAMP_DETAIL_SPREAD = 6.0                  # sRGB 8-bit standard deviation of the lamp's own texels
# lbk_ch1_custom MTPR (native shader lighting_ch1normlitertint; .scratch/fh4-lamp-detail-research):
TINT_TEXTURE, TINT_SWITCH = 0x4C96A196, 0x0F70E9CC        # t19: surface RGB in place of the constant tint
GLOW_TEXTURE_SLOT, GLOW_SWITCH = 0x44EC5833, 0x0BF3318B   # t17: the lamp glow (`*_lite`), lit by the function
GLOW_FUNCTION, GLOW_COLOUR, GLOW_RED_ONLY = 0x493073A0, 0xC308C931, 0x07ACB91F
GLOW_SCALE_A, GLOW_SCALE_B, DETAIL_NORMAL = 0x6F45C5F1, 0xF9F19BA6, 0x553D641D
# The same values on the car's lights_smooth_ch1 block (fh4_model.lamp_parameters, fh4.lamp_texture_parameters).
LAMP_FUNCTION, LAMP_COLOUR, LAMP_SCALE_A, LAMP_SCALE_B = 0x19416CFE, 0x448306EA, 0x1364DE85, 0xA7CAF8DD


# ch1emissive_difnorm (exterior_donotuse/emissive_001; .scratch/fh4-rear-optics-audit): t18 is the diffuse base
# (UV0, linear 0.001-0.75), t19 the lit image; the light function blends base -> lit and lights t19 by
# 0.05 x 0x1364de85. lbk_ch1_custom (lamp01/02) put the atlas only into the Fresnel F0 of its reflections, so the
# Golf GTI '06 wing ring read unlike its trunk half (textured_reflector: diffuse atlas) at every angle (owner).
LAMP_DIFFUSE_MATERIAL = "exterior_donotuse/emissive_001.materialbin"
BASE_TEXTURE, BASE_SWITCH, LIT_TEXTURE, LIT_SWITCH = 0x810E7224, 0x04F8F9FA, 0xEA46F702, 0x3289AC84
EMISSIVE_FUNCTION, EMISSIVE_SCALE, EMISSIVE_NORMAL = 0x19416CFE, 0x1364DE85, 0x553D641D
EMISSIVE_GAIN = 0.05                      # ch1emissive_difnorm: lit x function x 0.05 x EMISSIVE_SCALE
# Patterned lamp lenses (FM3 ACU_42_NSX_02 detail_glass_red/clear: the regular grid of lights_LOD0.xds under their
# own UV): native lit glass (lighting_gls_ch1diffuse_ch2norm, bucket 60, ATST 01 01) whose t18 RGB from UV0 is the
# transmission colour, so the pattern tints what is seen through the lens and never covers it (the Integra cover
# texture hid the light). Its own glow (t22 x 0x9bced46e) stays off: the lamps behind the lens light.
LENS_DETAIL_MATERIAL = "exterior_litglass/gls_ch1diffusemasklite_ch2normalpha.materialbin"
LENS_TEXTURE, LENS_GLOW_COLOUR = 0x8DE37ACA, 0x9BCED46E
# The template binds carpacktypes placeholders. Native lenses (BMW_M5_95 glassLTL/RTL gls_red, gls_amber) replace
# the UV0 ones with the car's own: glow t22 (the template's reads "CH_1" and showed through the NSX '02 lenses,
# optics01) and the opacity mask t19 (lightscombinemask_mask: ~0.14-0.23 over the lens, edges bright). They keep
# the detail-UV opacity t16 and normal t26 of the template; white there drew the NSX lenses opaque (optics02).
# Glow: a black car swatch; t19: a car swatch at LENS_OPACITY_LEVEL.
LENS_GLOW_TEXTURE, LENS_OPACITY = 0x44EC5833, 0x71AB8AA9
# The detail-UV opacity t16 and normal t26 placeholders (ch2_normao_diffopac_opac: BC4 0 with the letters "CH_2"
# at 255; _nrml: the letters embossed) tiled "CH_2" over our lenses, whose UV1 is FM's real detail UV (owner,
# optics03). t16: black (the placeholder's own ground, no detail opacity); t26: the library default normal.
LENS_DETAIL_OPACITY, LENS_NORMAL = 0x698CA64F, 0xF9E8078D
FLAT_NORMAL = chr(92).join(("Game:", "Media", "_library", "textures", "swatches",
                            "defaultshaderb_nrml_ca108a9f-8d3c-4ce1-bea5-16ee53bf0018.swatchbin"))
LENS_OPACITY_LEVEL = 0.18                 # linear; native BMW_M5_95 mask median 36-58 of 255 over the lenses
LENS_DETAIL_SPREAD = 6.0                  # sRGB 8-bit, as LAMP_DETAIL_SPREAD
CLEAR_LENS_PEAK = 0.9                     # linear transmission of the brighter clear-lens texels (P90)


RED_LENS_FILTER = (1.0, 0.003035 / 0.304987, 0.000607 / 0.304987)   # library gls_colored tint, normalised


def red_lens_components(grouped, textures):
    """Exterior components whose lamps sit under a red lens (uncovered_lamps' test): the lens itself, a red
    lens tinted from the atlas, or a taillight<side> under glass<side>TL with one."""
    tints = lens_tints(grouped, textures)
    covered = {component for (kind, component, label), tint in tints.items()
               if kind == "exterior" and label != "detail_glass_amber" and tint[0] > 30 * max(tint[1], tint[2])}
    covered |= {c.casefold() for c, draws in grouped.get("exterior", {}).items()
                if any(d.source_material.casefold() in ("detail_glass_red", "red_glass") for d in draws)}
    out = set(covered)
    for component in grouped.get("exterior", {}):
        key = component.casefold()
        if key.startswith("taillight") and f"glass{key[len('taillight'):]}tl" in covered:
            out.add(key)
    return out


def _with_float(block, version, key, value):
    """`block` with float `key` = value, the record added from the lamp donor when the template lacks it."""
    from . import fh4_model, fh4_mtpr
    records, trailer = fh4_mtpr.parse(block, version)
    if key not in {r[0] for r in records}:
        donor = fh4_model.lamp_donor()
        record, = [r for r in fh4_mtpr.parse(bytes.fromhex(donor["mtpr"]), donor["version"])[0] if r[0] == key]
        block = fh4_mtpr.build(records + [record], trailer, version)
    return fh4_mtpr.patch(block, {key: value}, version)


def _lamp_texels(draw, pixels, samples=6):
    """sRGB texels under `draw`: a barycentric grid of `samples` per side on every triangle."""
    height, width = pixels.shape[:2]
    steps = [(i / samples, j / samples) for i in range(samples + 1) for j in range(samples + 1 - i)]
    uv = draw.uv0[draw.indices] % 1                                     # (n, 3, 2)
    points = np.concatenate([uv[:, 0] * (1 - a - b) + uv[:, 1] * a + uv[:, 2] * b for a, b in steps])
    return pixels[np.clip((points[:, 1] * height).astype(int), 0, height - 1),
                  np.clip((points[:, 0] * width).astype(int), 0, width - 1), :3]


THIN_LAMP_TEXELS = 40      # a textured lamp section this many texels tall (or wide) or less is a strip
THIN_LAMP_ASPECT = 8       # ... and this many times longer than it is tall


def smooth_thin_lamps(pixels, strips, others):
    """`pixels` with each thin lamp strip's texel rectangle low-passed (median 3, then Gaussian 1 texel), its mean
    colour kept; texels another draw samples are left alone.

    The POR_CaymanS_06 trunk stop (8 triangles, 640 x 32 texels of lights_LOD0) is a photo with block noise and
    fine ribs: at its size on screen it shimmered (owner, fixes16). EXPANDED_GARAGE_THIN_LAMP_FILTER=off: as before."""
    from scipy import ndimage
    if not strips or os.environ.get("EXPANDED_GARAGE_THIN_LAMP_FILTER") == "off":
        return pixels
    height, width = pixels.shape[:2]
    used = np.zeros((height, width), bool)
    for draw in others:
        uv = _lamp_uv(draw) % 1
        used[np.clip((uv[:, 1] * height).astype(int), 0, height - 1),
             np.clip((uv[:, 0] * width).astype(int), 0, width - 1)] = True
    out = pixels.copy()
    for draw in strips:
        uv = draw.uv0[draw.indices.ravel()] % 1
        x0, x1 = int(uv[:, 0].min() * width), int(np.ceil(uv[:, 0].max() * width))
        y0, y1 = int(uv[:, 1].min() * height), int(np.ceil(uv[:, 1].max() * height))
        block = pixels[y0:y1, x0:x1, :3].astype(np.float32)
        smooth = ndimage.gaussian_filter(ndimage.median_filter(block, size=(3, 3, 1)), sigma=(1, 1, 0))
        smooth += block.mean(axis=(0, 1)) - smooth.mean(axis=(0, 1))
        free = ~used[y0:y1, x0:x1]
        target = out[y0:y1, x0:x1, :3]
        target[free] = np.round(np.clip(smooth, 0, 255))[free].astype(np.uint8)
    return out


def _lamp_uv(draw, samples=6):
    steps = [(i / samples, j / samples) for i in range(samples + 1) for j in range(samples + 1 - i)]
    uv = draw.uv0[draw.indices]
    return np.concatenate([uv[:, 0] * (1 - a - b) + uv[:, 1] * a + uv[:, 2] * b for a, b in steps])


def thin_lamp_strip(draw, pixels):
    height, width = pixels.shape[:2]
    uv = draw.uv0[draw.indices.ravel()] % 1
    w, h = np.ptp(uv[:, 0]) * width, np.ptp(uv[:, 1]) * height
    return min(w, h) <= THIN_LAMP_TEXELS and max(w, h) >= THIN_LAMP_ASPECT * max(min(w, h), 1)


def textured_lamps(root, ir, alias, grouped, car_parameters, library):
    """Rear lamp faces with the FM4 lamp atlas as their surface (lbk_ch1_custom), in place of one flat colour.

    FM4 tail/reverse techniques colour the lamp face from LightsSampler, the honeycomb and cell detail included
    (owner, FM3 ACU_42_NSX_02 left lamp: red pattern with the reversing lens textured white). Our
    lights_smooth_ch1 (lighting_ch1simple) reads the atlas only as glow scaled by the light function, so with the
    lamp off the face was flat: VW_GolfGTi_06 honeycomb, ALF_Mito_09 cells, the NSX '02 centre panel.
    lbk_ch1_custom, the native lit reflector of 526 FH4 rear lamp MatIs, reads two textures: the atlas RGB tints its
    reflections (t19, alpha 255: no premultiplied BC7), and the same `*_lite` glow as before lights by function.
    The draws stay opaque (bucket 17) with their own geometry, so the lens over them and the light through it are
    untouched; glass is never moved (the whole-lens texture on the Integra hid the light).
    Only rear lamp faces (mean z < 0) of functions LAMP_DETAIL_FUNCTIONS whose own texels vary
    (LAMP_DETAIL_SPREAD) move; flat ones keep the fix10 colour.
    EXPANDED_GARAGE_LAMP_DETAIL=on (default since the owner accepted the pilot, 2026-12-09) every car,
    =pilot LAMP_DETAIL_PILOTS only, =off none.
    Returns ({(kind, component): {(label, member): (version, MTPR)}}, {member: swatchbin}, report)."""
    from . import fh4_model, fh4_mtpr
    from .fh4 import LAMP_DETAIL_MATERIAL, lamp_glow_path, library_mtpr
    diffuse = os.environ.get("EXPANDED_GARAGE_LAMP_DETAIL_SHADER", "diffuse") != "lbk"
    target = LAMP_DIFFUSE_MATERIAL if diffuse else LAMP_DETAIL_MATERIAL
    from .fh4_material_contract import canonical
    from .fh4_presentation import swatch_bc7
    mode = os.environ.get("EXPANDED_GARAGE_LAMP_DETAIL", "on")
    report = {"mode": mode, "draws": []}
    if (mode == "off" or mode == "pilot" and alias.casefold().removeprefix("eg_") not in LAMP_DETAIL_PILOTS
            or library is None or os.environ.get("EXPANDED_GARAGE_LAMP_TEXTURE") == "off"):
        return {}, {}, report
    textures = Textures(root, ir, alias)
    atlases = {False: next((textures.pixels(s) for s in ATLASES["lights"] if textures.pixels(s) is not None), None),
               True: next((textures.pixels(s) for s in ATLASES["lights"][::-1] if textures.pixels(s) is not None), None)}
    if atlases[False] is None:
        return {}, {}, report
    template, version = library_mtpr(library, target)
    red_covered = red_lens_components(grouped, textures)
    version = tuple(version)
    surfaces, payloads, out = {}, {}, {}
    # Thin textured strips are smoothed in the surface and glow they bake from (smooth_thin_lamps); the spread that
    # decides whether a face is textured still reads the source texels.
    source_atlases = dict(atlases)
    for far in (False, True):
        if atlases[far] is None:
            continue
        lamp_draws = [(component, d) for component, draws in grouped.get("exterior", {}).items() for d in draws
                      if (d.lod > 0) == far and len(d.indices)]
        strips = [d for _, d in lamp_draws if not d.transparent and d.target_material.lower() == fh4_model.LAMP_MATERIAL
                  and fh4_model.LAMP_FUNCTIONS.get(canonical(d.source_material), (None,))[0] in LAMP_DETAIL_FUNCTIONS
                  and float(d.positions[:, 2].mean()) < 0 and thin_lamp_strip(d, atlases[far])]
        others = [d for component, d in lamp_draws if not any(d is x for x in strips)
                  and (atlas_source(d.source_material.casefold(), "exterior", component) == "lights"
                       or d.target_material.lower() == fh4_model.LAMP_MATERIAL)]
        atlases[far] = smooth_thin_lamps(atlases[far], strips, others)
        report.setdefault("thin_strips", []).extend(
            {"far": far, "label": d.source_material, "triangles": len(d.indices)} for d in strips)
    for component, draws in grouped.get("exterior", {}).items():
        chosen = {}
        for index, draw in enumerate(draws):
            label = canonical(draw.source_material)
            # An inferred turn lamp (functions 20/21, front or rear) is a reflector that lights: the atlas it shows
            # with the lamp off stays its base, however even, and only the lit image is its function's.
            inferred = getattr(draw.signal, "origin", None) == "inferred"
            if draw.transparent or draw.target_material.lower() != fh4_model.LAMP_MATERIAL or not inferred and (
                    fh4_model.LAMP_FUNCTIONS.get(label, (None,))[0] not in LAMP_DETAIL_FUNCTIONS
                    or float(draw.positions[:, 2].mean()) >= 0):
                continue
            chosen.setdefault((draw.source_material, draw.lod > 0), []).append(index)
        for (label, far), indices in sorted(chosen.items()):
            pixels = atlases[far]
            texels = np.concatenate([_lamp_texels(draws[i], source_atlases[far]) for i in indices]).astype(np.float64)
            spread = float(texels.std(axis=0).max())
            entry = {"component": component, "label": label, "far": far, "spread": round(spread, 2),
                     "triangles": int(sum(len(draws[i].indices) for i in indices))}
            report["draws"].append(entry)
            lamp = (car_parameters.get((canonical(label) + FAR, fh4_model.LAMP_MATERIAL)) if far else None) or (
                car_parameters.get((canonical(label), fh4_model.LAMP_MATERIAL)))
            resting = all(getattr(draws[i].signal, "origin", None) == "inferred" for i in indices)
            if (spread < LAMP_DETAIL_SPREAD and not resting) or lamp is None:
                entry["textured"] = False
                continue
            if far not in surfaces:
                rgba = pixels.copy()
                rgba[..., 3] = 255
                role = "surface_lod15" if far else "surface"
                member, path = lamp_glow_path(alias, role)
                payloads[member] = swatch_bc7(Path(member).stem, rgba.shape[1], rgba.shape[0], rgba.tobytes())
                surfaces[far] = path
            glow = fh4_mtpr.values(lamp[1], lamp[0])
            _, glow_path = lamp_glow_path(alias, "lite_lod15" if far else "lite")
            name = label + FAR if far else label
            if diffuse:
                # The atlas is the base; the lit image is the glow lights_smooth_ch1 draws: the red channel of the
                # `*_lite` texture (atlas x FM4 glow mask) x the lamp colour (lighting_ch1simple with 0x07acb91f
                # 0), at its strength (0x1364de85 x 0xa7caf8dd). The lite RGB itself clipped pink and white at
                # that gain (Golf GTI '06 ring, NSX '02 lamps behind their red lens: owner, optics01).
                colour = tuple(float(c) for c in glow[LAMP_COLOUR][:3])
                if colour[0] > 30 * max(colour[1:]) and component.casefold() not in red_covered:
                    # Native red lamps glow behind red glass (gls_colored 0.305, 0.003, 0.0006) that takes out
                    # the colour's green and blue; a face under clear glass (Golf GTI '06 and MiTo rings) at x32
                    # clipped that green to white in the tunnel's exposure (owner, optics02). The lens's filter.
                    colour = tuple(c * f for c, f in zip(colour, RED_LENS_FILTER))
                lit_role = "lit_" + "".join(f"{round(c * 255):02x}" for c in colour) + ("_lod15" if far else "")
                if lit_role not in surfaces:
                    straight = pixels[..., :3].astype(np.float32) / 255
                    mask = pixels[..., 3:4].astype(np.float32) / 255
                    linear = ((straight[..., :1] * mask) ** 2.2) * np.asarray(colour, np.float32)
                    rgba = np.empty_like(pixels)
                    rgba[..., :3] = np.round(np.clip(linear, 0, 1) ** (1 / 2.2) * 255).astype(np.uint8)
                    rgba[..., 3] = 255
                    member, path = lamp_glow_path(alias, lit_role)
                    payloads[member] = swatch_bc7(Path(member).stem, rgba.shape[1], rgba.shape[0], rgba.tobytes())
                    surfaces[lit_role] = path
                glow_path = surfaces[lit_role]
                block = fh4_mtpr.patch(template, {BASE_SWITCH: 1, LIT_SWITCH: 1, EMISSIVE_NORMAL: 0,
                                                  EMISSIVE_FUNCTION: glow[LAMP_FUNCTION]}, version)
                block = _with_float(block, version, EMISSIVE_SCALE,
                                    float(glow[LAMP_SCALE_A]) * float(glow[LAMP_SCALE_B]) / EMISSIVE_GAIN)
                block = fh4_mtpr.set_textures(block, {BASE_TEXTURE: surfaces[far], LIT_TEXTURE: glow_path}, version)
                out.setdefault(("exterior", component.casefold()), {})[(name, target)] = (version, block)
                for i in indices:
                    draws[i] = replace(draws[i], target_material=target)
                entry["textured"] = True
                continue
            block = fh4_mtpr.patch(template, {
                TINT_SWITCH: 1, GLOW_SWITCH: 1, GLOW_FUNCTION: glow[LAMP_FUNCTION], GLOW_COLOUR: glow[LAMP_COLOUR],
                GLOW_RED_ONLY: 0, GLOW_SCALE_A: glow[LAMP_SCALE_A], GLOW_SCALE_B: glow[LAMP_SCALE_B],
                DETAIL_NORMAL: 0}, version)
            block = fh4_mtpr.set_textures(block, {TINT_TEXTURE: surfaces[far], GLOW_TEXTURE_SLOT: glow_path}, version)
            out.setdefault(("exterior", component.casefold()), {})[(name, LAMP_DETAIL_MATERIAL)] = (version, block)
            for i in indices:
                draws[i] = replace(draws[i], target_material=LAMP_DETAIL_MATERIAL)
            entry["textured"] = True
    return out, payloads, report


def front_transmission(linear, samples):
    """Bound clear cover contrast without inheriting atlas alpha or bulb tint."""
    luminance = linear @ np.array([0.2126, 0.7152, 0.0722], np.float32)
    reference = (samples.astype(np.float32) / 255) ** 2.2
    low, high = np.percentile(reference @ np.array([0.2126, 0.7152, 0.0722]), [10, 90])
    # Avoid stretching compression noise or making dark ribs opaque.
    value = np.clip((luminance - low) / max(high - low, 0.18), 0, 1)
    return (0.62 + 0.36 * value)[..., None]


def textured_lenses(root, ir, alias, grouped, library):
    """Lamp lenses whose own atlas texels carry a pattern, on native lit glass with that pattern as their
    transmission colour (LENS_DETAIL_MATERIAL), in place of one tint (gls_colored, lens_tints) or none (gls_clear).

    FM3/FM4 lens techniques (detail_glass_*, lights_glass) sample the lamp atlas through UV0; the NSX '02 side and
    trunk lenses carry a regular grid there that our single averaged tint dropped (owner, lamp02). Per texel the
    linear atlas colour is scaled as lens_tints scales the mean (red: the mean's peak to LENS_TINT_PEAK), clear
    lenses to CLEAR_LENS_PEAK at the P90 texel, so the mean transmission stays where it was. LOD0 and LOD1-5
    sample their own atlases (separate swatches and MatIs). Rear lamps and selected clear headlamp covers. Pilots and switches as
    textured_lamps;
    EXPANDED_GARAGE_LENS_DETAIL=off keeps the flat lenses.
    Returns ({(kind, component): {(label, member): (version, MTPR)}}, {member: swatchbin}, report)."""
    from . import fh4_mtpr
    from .fh4 import lamp_glow_path, library_mtpr
    from .fh4_presentation import swatch_bc7
    mode = os.environ.get("EXPANDED_GARAGE_LAMP_DETAIL", "on")
    report = {"mode": mode, "lenses": []}
    if (mode == "off" or mode == "pilot" and alias.casefold().removeprefix("eg_") not in LAMP_DETAIL_PILOTS
            or library is None or os.environ.get("EXPANDED_GARAGE_LAMP_TEXTURE") == "off"
            or os.environ.get("EXPANDED_GARAGE_LENS_DETAIL") == "off"):
        return {}, {}, report
    textures = Textures(root, ir, alias)
    atlases = {False: next((textures.pixels(s) for s in ATLASES["lights"] if textures.pixels(s) is not None), None),
               True: next((textures.pixels(s) for s in ATLASES["lights"][::-1] if textures.pixels(s) is not None), None)}
    if atlases[False] is None:
        return {}, {}, report
    template, version = library_mtpr(library, LENS_DETAIL_MATERIAL)
    version = tuple(version)
    flat = ("exterior_glass/gls_colored.materialbin", "exterior_glass/gls_clear.materialbin")
    out, payloads, swatches = {}, {}, {}
    groups = []
    for component, draws in grouped.get("exterior", {}).items():
        chosen = {}
        for index, draw in enumerate(draws):
            label = draw.source_material.casefold()
            # Every FM lens technique samples the lamp atlas (detail_glass_clear included, which atlas_source leaves
            # to the untinted gls_clear). Avoid stacked internal glass and tinted signals.
            front = float(draw.positions[:, 2].mean()) >= 0
            if front and (os.environ.get("EXPANDED_GARAGE_FRONT_DETAIL") == "off"
                          or component.casefold() not in {"glasslhl", "glassrhl", "lexanlhl", "lexanrhl"}
                          or label != "detail_glass_clear"
                          or draw.target_material.lower() != flat[1]):
                continue
            if (not draw.transparent or draw.target_material.lower() not in flat
                    or not (label.startswith("detail_glass_")
                            or atlas_source(label, "exterior", component) == "lights")):
                continue
            chosen.setdefault((draw.source_material, draw.lod > 0, front), []).append(index)
        for (label, far, front), indices in sorted(chosen.items()):
            texels = np.concatenate([_lamp_texels(draws[i], atlases[far]) for i in indices]).astype(np.float64)
            spread = float(texels.std(axis=0).max())
            entry = {"component": component, "label": label, "far": far, "spread": round(spread, 2),
                     "triangles": int(sum(len(draws[i].indices) for i in indices)), "textured": False}
            report["lenses"].append(entry)
            entry["front"] = front
            if front and (entry["triangles"] < 16 or spread < 24):
                continue
            if spread >= LENS_DETAIL_SPREAD:
                groups.append((component, draws, label, far, indices, texels, entry))
    # One scale per lens technique and atlas, as FM3/FM4 give one GlassColor per technique: every part with the
    # same lens shares its swatch (NSX '02 side lenses and trunk panel).
    pooled = {}
    for component, draws, label, far, indices, texels, entry in groups:
        clear = draws[indices[0]].target_material.lower().endswith("gls_clear.materialbin")
        if not entry["front"]:
            pooled.setdefault((canonical_role(label), far, clear), []).append(texels)
    scales = {}
    means = {}
    for (role, far, clear), parts in pooled.items():
        means[role, far] = ((np.concatenate(parts) / 255) ** 2.2).mean(axis=0)
        linear = (np.concatenate(parts) / 255) ** 2.2
        scales[role, far] = (CLEAR_LENS_PEAK / max(float(np.percentile(linear.max(axis=1), 90)), 1e-3) if clear else
                             lens_peak(role) / max(float(linear.mean(axis=0).max()), 1e-3))
    for component, draws, label, far, indices, texels, entry in groups:
        pixels = atlases[far]
        front = entry["front"]
        if front:
            role = "lens_front_" + component.casefold()
        else:
            scale = scales[canonical_role(label), far]
            entry["scale"] = round(scale, 3)
            role = f"lens_{canonical_role(label)}"
        role += "_lod15" if far else ""
        if role not in swatches:
            rgba = pixels.copy()
            linear = (rgba[..., :3].astype(np.float32) / 255) ** 2.2
            clear = draws[indices[0]].target_material.lower().endswith("gls_clear.materialbin")
            if not clear and os.environ.get("EXPANDED_GARAGE_LENS_DETAIL_HUE") != "texel":
                # A tinted lens keeps its colour: the pattern only scales the lens's mean colour by the texel's
                # brightness. As the texel colour, the bright ribs of the Integra red and amber tail
                # lenses passed white light (owner, 2026-12-13). EXPANDED_GARAGE_LENS_DETAIL_HUE=texel: as before.
                mean = np.asarray(means[canonical_role(label), far], np.float32)
                linear = mean * (linear.max(axis=-1, keepdims=True) / max(float(mean.max()), 1e-3))
            if front:
                linear = front_transmission(linear, texels)
            elif scale > 1:
                # A dark lens is lifted by its mean x (scale - 1), not multiplied: x5.6 on the Golf GTI '06
                # spoiler stop lens (photo texture with LED dots and block noise) magnified the noise (owner, optics03).
                linear = linear + np.asarray(means[canonical_role(label), far], np.float32) * (scale - 1)
            else:
                linear = linear * scale
            rgb = np.clip(linear, 0, 1) ** (1 / 2.2)
            rgba[..., :3] = np.round(rgb * 255).astype(np.uint8)
            rgba[..., 3] = 255
            member, path = lamp_glow_path(alias, role)
            payloads[member] = swatch_bc7(Path(member).stem, rgba.shape[1], rgba.shape[0], rgba.tobytes())
            swatches[role] = path
        if "black" not in swatches:
            member, swatches["black"] = lamp_glow_path(alias, "black")
            payloads[member] = swatch_bc7(Path(member).stem, 8, 8, bytes([0, 0, 0, 255] * 64))
        opacity = "front_opacity" if front else "opacity"
        if opacity not in swatches:
            level = round((0.08 if front else LENS_OPACITY_LEVEL) ** (1 / 2.2) * 255)
            member, swatches[opacity] = lamp_glow_path(alias, "lens_" + opacity)
            payloads[member] = swatch_bc7(Path(member).stem, 8, 8, bytes([level, level, level, 255] * 64))
        block = fh4_mtpr.patch(template, {LENS_GLOW_COLOUR: (0.0, 0.0, 0.0, 1.0)}, version)
        block = fh4_mtpr.set_textures(block, {LENS_TEXTURE: swatches[role], LENS_GLOW_TEXTURE: swatches["black"],
                                              LENS_OPACITY: swatches[opacity],
                                              LENS_DETAIL_OPACITY: swatches["black"], LENS_NORMAL: FLAT_NORMAL},
                                     version)
        name = label + FAR if far else label
        out.setdefault(("exterior", component.casefold()), {})[(name, LENS_DETAIL_MATERIAL)] = (version, block)
        for i in indices:
            draws[i] = replace(draws[i], target_material=LENS_DETAIL_MATERIAL)
        entry["textured"] = True
    return out, payloads, report


def canonical_role(label):
    """Swatch role fragment of a source label."""
    return re.sub(r"[^a-z0-9]+", "_", label.casefold()).strip("_")


# FM3 `matte_colors` (Media/Cars/ShaderSettings/Normal.xml, the only *_colors technique there) draws its PaintColor
# (0,0,0,1) where the car atlas is the plain white paint area: the POR_CaymanS_06 wiper arms and frames map
# 916 triangles each onto 255/255/255 nodamage_LOD0 texels and read black in FM3, white in FH4 through the
# texture branch (owner, wp01; .scratch/fh4-cayman-autoshow-audit).
SOURCE_PAINT_COLOURS = {"fm3": {"matte_colors": (0.0, 0.0, 0.0, 1.0)}}
PAINT_AREA_TEXEL = 250    # sRGB, each channel
# Other texels a component may sample and still take the paint colour: near black (POR_CaymanS_06 a_pillar: the
# white housings beside 21/21/21 trim), indistinguishable from FM3's PaintColor 0.
PAINT_AREA_DARK = 40


EMPTY_ATLAS_SHARE = 0.95   # samples of a part that must agree for empty_atlas_parameters


def _atlas_samples(draws, pixels, samples=4):
    """RGBA texels under the triangles of `draws` (barycentric grid, corners pulled 10% inward)."""
    height, width = pixels.shape[:2]
    steps = [(i / samples, j / samples) for i in range(samples + 1) for j in range(samples + 1 - i)]
    out = []
    for d in draws:
        uv = d.uv0[d.indices] % 1
        mid = uv.mean(axis=1, keepdims=True)
        uv = mid + 0.9 * (uv - mid)
        points = np.concatenate([uv[:, 0] * (1 - a - b) + uv[:, 1] * a + uv[:, 2] * b for a, b in steps])
        out.append(pixels[np.clip((points[:, 1] * height).astype(int), 0, height - 1),
                          np.clip((points[:, 0] * width).astype(int), 0, width - 1)])
    return np.concatenate(out) if out else np.zeros((0, 4), np.uint8)


def empty_atlas_parameters(root, ir, alias, grouped, parameters, views):
    """{(kind, component): {(label, member): (version, MTPR)}}: wiper parts whose LOD0 body-atlas texels are the
    empty white (255/255/255, alpha 0) while the far atlas holds an opaque dark colour at the same UVs, as that
    far colour with the texture branch off, on the near LOD only.

    FM4 ACU_NSX_97 wiperl/wiperr plastic2 sample 255/255/255/0 on nodamage_LOD0 and 2/4/2/255 on nodamage at every
    vertex: the arms and blades read white in FH4 (owner, fixes16). `views`: {wiper model: the part it is drawn as}.
    Other parts and the rest of plastic2 keep the atlas. EXPANDED_GARAGE_WIPER_EMPTY_ATLAS=atlas: as before."""
    if not views or os.environ.get("EXPANDED_GARAGE_WIPER_EMPTY_ATLAS") == "atlas":
        return {}
    textures = Textures(root, ir, alias)
    out = {}
    for kind, components in grouped.items():
        for component, draws in components.items():
            if component not in views:
                continue
            for label, member in {(d.source_material, d.target_material) for d in draws if d.lod == 0}:
                key = (label, member)
                source = atlas_source(label, kind, views[component])
                if key not in parameters or source != "body" or member != EXTERIOR_ATLAS_PLASTIC + ".materialbin":
                    continue
                near, far = (textures.pixels(s) for s in ATLASES[source])
                chosen = [d for d in draws if d.source_material == label and d.lod == 0 and len(d.indices)]
                if near is None or far is None or not chosen:
                    continue
                a, b = _atlas_samples(chosen, near), _atlas_samples(chosen, far)
                empty = (a[:, 3] < 16) & np.all(a[:, :3] >= PAINT_AREA_TEXEL - 10, axis=1)
                dark = (b[:, 3] > 240) & (b[:, :3].max(axis=1) <= 64)
                if empty.mean() < EMPTY_ATLAS_SHARE or dark.mean() < EMPTY_ATLAS_SHARE:
                    continue
                colour = srgb_to_linear(np.median(b[dark, :3], axis=0) / 255)
                version, block = parameters[key]
                block = fh4_mtpr.patch(block, {"CH1DiffColTextureSwitchBool": 0,
                                               "DiffuseColorGroupColorParam": (*map(float, colour), 1.0)}, version)
                out.setdefault((kind, component.casefold()), {})[key] = (version, block)
    return out


def paint_area_parameters(root, ir, alias, grouped, parameters, views=None):
    """{(kind, component): {(label, member): (version, MTPR)}}: the atlas plastic of a technique with a source
    PaintColor, as that colour with the texture branch off, for components whose draws of it sample the atlas's
    white paint area (and otherwise only near black) at every triangle centre. `parameters`: the car-wide atlas blocks; `views`:
    {component: the part it is drawn as} (wipers: a_pillar).
    EXPANDED_GARAGE_PAINT_AREA=atlas keeps the texture."""
    colours = SOURCE_PAINT_COLOURS.get(ir["vehicle"].get("source_game"), {})
    if not colours or os.environ.get("EXPANDED_GARAGE_PAINT_AREA") == "atlas":
        return {}
    textures = Textures(root, ir, alias)
    out = {}
    for kind, components in grouped.items():
        for component, draws in components.items():
            for label, member, far in {(d.source_material, d.target_material, d.lod > 0) for d in draws}:
                name = label.casefold()
                key = (far_name(label) if far else label, member)
                source = atlas_source(label, kind, (views or {}).get(component, component))
                if (name not in colours or key not in parameters or source not in ATLASES
                        or member != EXTERIOR_ATLAS_PLASTIC + ".materialbin"):
                    continue
                suffix = ATLASES[source][1 if far else 0]
                pixels = textures.pixels(suffix)
                if pixels is None:
                    pixels = textures.pixels(ATLASES[source][0 if far else 1])
                uv = [d.uv0[d.indices].mean(axis=1) for d in draws
                      if d.source_material == label and (d.lod > 0) == far and len(d.indices)]
                if pixels is None or not uv:
                    continue
                uv = np.concatenate(uv) % 1
                height, width = pixels.shape[:2]
                rgb = pixels[np.clip((uv[:, 1] * height).astype(int), 0, height - 1),
                             np.clip((uv[:, 0] * width).astype(int), 0, width - 1), :3]
                white = np.all(rgb >= PAINT_AREA_TEXEL, axis=1)
                if not white.any() or not np.all(white | np.all(rgb <= PAINT_AREA_DARK, axis=1)):
                    continue
                version, block = parameters[key]
                block = fh4_mtpr.patch(block, {"CH1DiffColTextureSwitchBool": 0,
                                               "DiffuseColorGroupColorParam": colours[name]}, version)
                out.setdefault((kind, component.casefold()), {})[key] = (version, block)
    return out


STRIPE_BORDER_TEXELS = 6 / 2048   # the white keyline of a stripe lies this close to it (share of the texture size)


def stripe_border_to_vary(base, weight):
    """Diagnostic (review A, CHE_CorvetteGS_10: a white keyline traces the stripe and stayed over a custom paint;
    all 229 and 86 white fixed samples lie within 6 texels of the stripe at 2048): white fixed texels within
    STRIPE_BORDER_TEXELS of the varying fill join it, so the keyline goes with the stripe. Independent emblems
    farther off stay fixed. EXPANDED_GARAGE_STRIPE_BORDER=stripe only."""
    from scipy.ndimage import distance_transform_edt
    reach = STRIPE_BORDER_TEXELS * max(weight.shape)
    near = distance_transform_edt(weight < .5) <= reach
    white = (base[..., :3].min(axis=2) > 190) & (base[..., 3] > 127) & (weight < .5)
    out = np.array(weight, dtype=np.float32, copy=True)
    out[near & white] = 1.0
    return out
