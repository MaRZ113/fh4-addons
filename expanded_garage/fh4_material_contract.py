"""Classify shared FH4 material bindings by their use in the generated scene."""

import os
import re
from dataclasses import dataclass
from enum import StrEnum


class MaterialUse(StrEnum):
    RUNTIME = "mandatory_runtime"
    VISIBILITY = "required_for_visibility"
    EFFECT = "required_for_functional_effects"
    FIDELITY = "fidelity_only"


@dataclass(frozen=True)
class SurfaceBinding:
    member: str
    use: MaterialUse
    transparent: bool = False
    drive_resolved: bool = True
    fidelity: str = "shared_base"
    trial_compatibility: str = "native_shared_binding"


LAMP_SURFACES = {"turn_light_left", "turn_light_right", "head_light", "head_light_lod0", "tail_light", "tail_light_lod0", "brake_light",
                 "reverse_light", "reverse_light_lod0", "turn_light", "hidhead", "fogwhite",
                 "slinlorange", "slinrorange", "taillight2s", "numplate", "indicator_left", "indicator_right",
                 "fullbeam", "oldhead", "fogred", "taillightst",
                 # FH1 lights techniques (ForzaHorizon1-ReImagined docs/modding/carbin-format.md: one lamp atlas,
                 # the technique picks colour and glow); census of the 69 FH1 cars FH4 lacks, phase 18.
                 "xenonhead", "head_light2", "drlwhite", "drlwhiteswitch", "drlinlwhite", "drlinrwhite", "drlorange",
                 "drlinlorange", "drlinrorange", "drlred", "slorange", "sidelightorange", "linred", "rinred",
                 "brinl", "brinr", "brkreverse", "lindtailside", "rindtailside", "lindtailsideunique",
                 "rindtailsideunique", "white_brake"}

# Spelling variants and suffixes of known techniques (FM4/FH1 census of the cars FH4 lacks, phase 18):
# the same shader under another name, a "2" copy, or occlusion/shadow flags on brake parts.
TECHNIQUE_ALIASES = {"black_glass_breakable": "black_glass", "body2": "body_2", "rim_bump_metal": "rim", "badge2": "badge", "misc2": "misc",
                     "metal2": "metal", "matt_colors2": "matte_colors", "matte_colors2": "matte_colors", "matt_colors": "matte_colors",
                     "gauge_emissive_alpha": "gauge_emissive", "z_gauge_emissive_alpha": "gauge_emissive",
                     "numberplate": "numplate", "red_glass": "detail_glass_red", "light_glass": "lights_glass",
                     "tail_light2": "tail_light", "tail_light_on": "tail_light", "headlight_paint": "paint",
                     "01___default": "frame", "lights_gls_tail_light": "lights_gls_taillightst",
                     "lights_gls_taillight2s": "lights_gls_taillightst",
                     "lights_gls_indicator_left": "detail_glass_amber",
                     "lights_gls_indicator_right": "detail_glass_amber",
                     "lights_gls_noemit": "lights_gls_oldhead", "lights_gls_reverse_light": "lights_gls_oldhead",
                     "lights_gls_hidhead": "lights_gls_oldhead", "window_2": "window", "glass_2": "glass",
                     "rubber_trim_2": "rubber_trim", "rubber_trime": "rubber_trim"}
# FM4/FM3 brake atlas sections named by view (MAS_15_MC12_05, FM3 calipers): the brake atlas like `misc`.
BRAKE_VIEW_NAMES = {"top", "back", "left_side", "right_side"}
# FH1 cabin gauge needles whose technique is their pose's name (trucks: BUS_TOUR_12, CHE_Express2500Cargo_05).
GAUGE_POSE_NAMES = {f"{g}_{p}" for g in ("speed", "tach", "fuel", "boost") for p in ("min", "mid", "max")}


def canonical(label, component_kind="", component=""):
    """The known technique a source label stands for (identity for labels already classified)."""
    name = label.casefold()
    if component_kind == "brake":
        name = re.sub(r"(_noocclude)?(_noshadows?)?$", "", name) or name
        if name in BRAKE_VIEW_NAMES or re.fullmatch(r"material__\d+", name):
            # 3ds Max default material on FM3 calipers (CHE_31_CorvetteZ06_05, NIS_VersaIE_09): the brake atlas.
            return "misc"
    if component_kind == "cockpit" and name in GAUGE_POSE_NAMES and name == component.casefold():
        return "gauge_needle"
    if re.fullmatch(r"material__\d+", name) and component.casefold().startswith("cage"):
        return "frame"
    return TECHNIQUE_ALIASES.get(name, name)


# FM4 cockpit surfaces take their colour (and printed labels, patterns, baked shading) from the car's
# cockpit atlas interior_LOD0.xds through UV0; FM4 techniques only add the finish. A bare FH4 library
# material dropped that colour, and `metal` (gear knob cap) / `reflector` (climate knob rings, dome lens)
# turned into bright metal and chrome. These classes now use the native textured cabin shader
# (int_ch1diffnormglossalpha) with the atlas as diffuse and a per-class gloss (GlossA_floatVal).
COCKPIT_ATLAS_MATERIAL = "interior_plastic/plastic_perforated_004"
COCKPIT_ATLAS_GLOSS = {
    "plastic": 0.35, "bump_plastic": 0.3, "bump_plastic2": 0.3, "interior": 0.35, "solid": 0.3, "stitching": 0.3,
    "black": 0.3, "frame": 0.3, "mottled": 0.3, "leather": 0.45, "bump_leather": 0.45,
    "bump_stitching": 0.2, "cloth": 0.1, "headliner": 0.1, "suede": 0.1, "bump_plastic3": 0.3, "rubber": 0.2, "metal": 0.6, "reflector": 0.55,
    # Cabin badges (RUF horn-pad logo, SX4/Integra console script) are drawn in the cockpit atlas; bound to
    # satin chrome the RUF wheel showed a blank chrome plate (owner, visual-52).
    "badge": 0.7,
}
# Cockpit components that are the exterior seen from inside sample the body textures, not the atlas.
COCKPIT_EXTERIOR_PARTS = ("hood", "mirror", "a_pillar", "glass", "cage")


# FM4 exterior emblems and badges draw the car's own logo and lettering (pre-shaded chrome) from
# nodamage_LOD0.xds through UV0; untextured chrome showed featureless blobs. Native badge shader
# badge_ch1difgloss (mfr_emblems/m_002) with its diffuse texture switched on carries that art.
EXTERIOR_ATLAS_MATERIAL = "mfr_emblems/m_002"
EXTERIOR_ATLAS_GLOSS = {"emblem": 0.9, "badge": 0.9}


# FM4 techniques that take their colour from the car's diffuse atlas (baseSampler: nodamage_LOD0.xds on LOD0,
# nodamage.xds on LOD1-5; tools/ForzaHorizon1-ReImagined-main docs/modding/carbin-format.md, "Samplers of the
# in-race shaders"). Bound to bare library plastics they lost it: SX4 grille back and lower intake grey (atlas
# 12-18, black), Integra intake painted (matte_colors bound to carpaint), RUF/Integra/SX4 discs untextured.
# Native exterior plastic with a CH1 diffuse map, the atlas there, gloss per FM4 class.
EXTERIOR_ATLAS_PLASTIC = "exterior_plastic/plastic_ch1_custom_diffusemap"
ATLAS_PLASTIC_GLOSS = {"plastic": 0.4, "plastic2": 0.4, "frame": 0.45, "matte": 0.15, "matte_colors": 0.15,
                       "misc": 0.5, "engine": 0.4, "dullplastic": 0.2, "cage": 0.4}
# Brake models: caliper/rotor/hub (FM4 `brake` on RUF, `misc` on Integra) draw the disc and caliper pictures
# of the same atlas (SX4 hub UVs centre on the disc drawn at 0.12, 0.68 of nodamage_LOD0).
# matte_colors on brakes (POR_997GT3RS_07 calipers, rotors) went to carpaint and took the body colour (owner).
BRAKE_ATLAS_GLOSS = {"shared_brake": 0.65, "caliper": 0.55, "rotor": 0.7, "drum": 0.7, "hub": 0.45, "brake": 0.7, "misc": 0.6, "metal": 0.7,
                    "front": 0.55, "matte_colors": 0.5}
# FM4 `emblem` blends the atlas art over the paint by the atlas alpha (Integra "Type R": letters on alpha 255,
# white background on alpha 0 shows the yellow body). Native alpha-tested sticker: diffuse + opacity mask.
EXTERIOR_STICKER = "exterior_misc/sticker_mfr_cutsom"
# Fixed (paint-independent) opaque body atlas art, beside the paint-coloured `stripe_badge` (fix-09).
STRIPE_ART = "stripe_art"
STRIPE_PAINT = "exterior_misc/carpaint_livery"
# FM4 grille1/grille2 (+_alpha) sample Shared.zip grille1_alpha.xds / grille2_alpha.xds (64x64 tiles, alpha the
# wire): the SX4 diamond mesh. Native alpha-tested metal with the tile as its opacity mask.
GRILLE_MESH = "exterior_metal/metal_ch1_custom"
# FM4 rim techniques sample the wheel archive's atlas (wheel_LOD0.xds / wheel.xds): SX4 dark grey spokes,
# Integra grey with the red H cap. Native wheel MatIs only override colours (wheel_paint carries no diffuse
# texture record), so the rim takes a textured native shader. FM4's `rim` technique is a painted dielectric
# (Shared.zip ShaderSettings/Normal.xml: SpecularAmount 0, SpecularColor 0, Fresnel index 1.65, CubeScale 1.5,
# PaintScale 0.75): the badge shader (mfr_emblems/m_002, two gloss lobes and a white reflection colour) read
# white on every rim in game however dark the texture (owner, fleet-ao-06). The textured exterior plastic is
# that dielectric. EXPANDED_GARAGE_WHEEL_SHADER=badge: the m_002 badge shader as before.
import os as _os
WHEEL_ATLAS = ("mfr_emblems/m_002" if _os.environ.get("EXPANDED_GARAGE_WHEEL_SHADER") == "badge"
               else EXTERIOR_ATLAS_PLASTIC)
WHEEL_ATLAS_GLOSS = 0.8 if WHEEL_ATLAS == "mfr_emblems/m_002" else 0.6
WHEEL_ATLAS_SURFACES = {"rim", "outer_rim", "wheel_emblem"}
# Native FH4 rims (780 stock wheels): the `rim` MatI is a wheelmaterials library preset with no parameter
# overrides at all (metalicpaint_* / aluminum_* / chrome_* / paint_*), except wheel_paint, whose MatI carries its
# colour (BMW_Z4_19 white, BMW_i8Roadster_19 blue); logos are separate wheel_badge / wheel_emblem models. In game
# (owner, fleet-ao-08..10): the stock rim honours the MatI overrides, but the player's rim paint rebuilds the rim
# from the library preset plus the paint's colour, dropping every override (fleet-ao-10 painted showed
# wheel_paint's placeholder pink with no texture) and keeping the preset's own finish (metalicpaint_lightgrey
# stayed metallic under matte; wheel_paint read as aluminium). Prismacolor (carpaint_pearl) does not set the base
# colour, so the preset's library colour shows through. The rim and lip therefore take wheelmaterials/paint_white:
# solid paint in the library itself (0x74226c85 1.0, flake 0x99cc69b1 0), white under prismacolor, the FM4 stock
# colour in its MatI; the FM4 atlas shading and logos ride over it as the rim layer (RIM_LAYERS), which no
# rim paint touches. EXPANDED_GARAGE_RIM_PAINT=off: the textured WHEEL_ATLAS as before.
RIM_PAINT = _os.environ.get("EXPANDED_GARAGE_RIM_PAINT_PRESET", "wheelmaterials/paint_white")
RIM_PAINT_COLOR = 0xc0cb2820            # carpaint_standard base colour
RIM_PAINT_TEXTURE_SWITCH = 0x7169ac81   # carpaint_standard: use the diffuse texture (fleet-ao-09 only)
RIM_PAINT_DIFFUSE = 0xbcab0b74          # carpaint_standard diffuse texture slot (fleet-ao-09 only)
# paint_white's own finish, restated so another EXPANDED_GARAGE_RIM_PAINT_PRESET keeps the solid stock look.
# EXPANDED_GARAGE_RIM_FINISH=preset: the preset's own.
RIM_SOLID_FINISH = ({} if _os.environ.get("EXPANDED_GARAGE_RIM_FINISH") == "preset"
                    else {0x74226c85: 1.0, 0x99cc69b1: 0.0, 0x86ef8fb1: 0.5, 0x2a57c2b6: 0.65})
RIM_PAINT_SURFACES = (set() if _os.environ.get("EXPANDED_GARAGE_RIM_PAINT") == "off"
                      else {"rim", "outer_rim"})
# Rim paint A/B per surface (2026-12-06): native rim MatIs carry no parameters at all (paint_white 70,
# paint_matteblack 863, metalicpaint_* ~200 stock wheels) or, on wheel_paint, only colour and finish values; ours
# carried the whole library block, texture slots included (0x3fdd205b is Prismacolor's flake normal). On the
# fleet-ao-10 screenshots the bare paint_matteblack barrel took Prismacolor fully, the overridden face did not.
# EXPANDED_GARAGE_RIM_AB="rim=wheelmaterials/metalicpaint_lightgrey:none;outer_rim=wheelmaterials/paint_white:colour":
# per surface the preset and its MatI: none (no parameters, as native) or colour (only the base colour).
# Default since rim-ab-04 (owner, 2026-12-07: paints fully under Prismacolor and matte, stock FM4 tone kept).
RIM_AB_DEFAULT = "rim=wheelmaterials/metalicpaint_lightgrey:colour;outer_rim=wheelmaterials/metalicpaint_lightgrey:colour"
RIM_AB = {name.strip(): tuple(rest.split(":")) for name, rest in
          (item.split("=") for item in (_os.environ.get("EXPANDED_GARAGE_RIM_AB", RIM_AB_DEFAULT) if _os.environ.get("EXPANDED_GARAGE_RIM_AB") != "legacy" else "").split(";") if item.strip())}
# Inside one carpaint_standard MatI the diffuse switch replaces the paint with the texture colour (fleet-ao-09:
# aluminium under black pearl; fleet-ao-10: the alpha layer drew every rim black). Native liveries are separate
# models over the paint; the FM4 rim atlas rides over the rim the same way: copies of the rim triangles
# (fh4.rim_layer_overlays) on the exterior sticker, the layer of fh4_source_atlas.rim_paint_layer (shading as
# black with alpha, logos opaque). EXPANDED_GARAGE_RIM_LAYER=off: the bare paint.
RIM_LAYERS = ({} if not RIM_PAINT_SURFACES or _os.environ.get("EXPANDED_GARAGE_RIM_LAYER") == "off"
              else {name + "_layer": name for name in RIM_PAINT_SURFACES})
# FM `bumper_frame` (the crash structure behind the bumper) samples Shared bumper_frame.xds, a dark grey
# (mean 68) frame picture. On the native undercarriage material it showed light grey bars and patches through the
# FM3 Aveo honeycomb grille (owner). fh4.make_models renames such draws to SHARED_FRAME when the IR carries the
# texture; they take the textured exterior plastic. EXPANDED_GARAGE_BUMPER_FRAME=undercarriage: as before.
SHARED_FRAME = "bumper_frame_textured"
SHARED_FRAME_GLOSS = 0.3
# FM4 lens techniques (detail_glass_*, lights_glass) colour the lens from the lamp atlas (LightsSampler):
# amber indicators, red tail lenses (RUF rear bar, Integra side repeater were clear).
# A clear-technique lens whose own lamp-atlas texels are coloured (DOD_91_ViperGTSR_00 lexanLHL/RHL yellow covers,
# fh4.chromatic_clear_lenses): tinted glass with the atlas colour.
TINTED_CLEAR_LENS = "detail_glass_tint"
TINTED_LENSES = {"detail_glass_red", "detail_glass_amber", "lights_glass", "lights_gls_taillightst", TINTED_CLEAR_LENS}
COCKPIT_BODY_PARTS = ("hood", "mirror", "a_pillar", "cage", "headlight", "taillight")
MIRROR_SURFACES = {"mirrorleft": "specificuse/mirrorleft", "mirrorright": "specificuse/mirrorright",
                   "mirrormiddle": "specificuse/mirrorcenter", "mirrorcenter": "specificuse/mirrorcenter"}


# MatI label of cabin badges (fh4.make_models renames them, also on the cabin parts drawn in the exterior view).
# MTPR blocks are keyed car-wide by (label, member): sharing `badge` with the exterior stickers gave one of the
# two the other's atlas and mask (owner, visual-56: RUF horn-pad logo in two tones).
CABIN_BADGE = "cabin_badge"
# FM2 shared-library brakes (fh4.shared_brake_model): native brakes/metal, never the car's body atlas.
SHARED_BRAKE = "shared_brake"
# FM4 `wood` (cockpit_wood): the car's own wood.xds through UV0, tiled (AST_DB7Zagato_03 UV0 -1.3..2.5), the texel
# times PaintScale 0.25. FH4's interior_wood shaders sample a tiled library wood through TEXCOORD1; the cabin
# atlas shader takes the car's texture on UV0 instead. fh4.wood_parameters relabels the draws when a car has
# the texture; without one `wood` stays on the plain fallback.
CABIN_WOOD = "cabin_wood"
CABIN_WOOD_GLOSS = 0.7   # lacquered veneer


def exterior_like(component_kind, component):
    """Exterior parts, and the cockpit copies of body parts (FM4 keeps hood/mirror LOD0 in the cockpit set)."""
    return component_kind == "exterior" or (component_kind == "cockpit"
                                            and component.casefold().startswith(COCKPIT_BODY_PARTS))


def atlas_source(label, component_kind="", component=""):
    """Which FM4 texture a surface's colour comes from: 'body' (nodamage), 'lights', 'wheel', 'grille1',
    'grille2' or None. EXPANDED_GARAGE_SOURCE_ATLAS=off: the visual-50 untextured bindings."""
    if os.environ.get("EXPANDED_GARAGE_SOURCE_ATLAS") == "off":
        return None
    name = canonical(label, component_kind, component)
    if (component_kind == "brake" and name == SHARED_BRAKE.casefold()
            and os.environ.get("EXPANDED_GARAGE_FM2_ROTOR0") != "off"):
        # FM2 library brakes (fh4.shared_brake_model) are UV-mapped to Media/Cars/Shared/rotor0.xds (drilled,
        # slotted and plain discs, calipers); as plain brakes/metal the HON_DoLuckNSX_94 and Wings West Civic
        # brakes drew untextured (owner, 2026-12-13). EXPANDED_GARAGE_FM2_ROTOR0=off: brakes/metal.
        return "rotor0"
    if component_kind == "brake" and name in ("badge", "emblem", "liverybadge"):   # liveryBadge: FM4 MAS_GranTurismoMC_10
        return "body"
    if component_kind == "brake" and name in BRAKE_ATLAS_GLOSS:
        return "body"
    if name == CABIN_BADGE:
        return "cabin_badge"
    if (component_kind == "cockpit" and name == "badge" and not component.casefold().startswith(COCKPIT_EXTERIOR_PARTS)
            and os.environ.get("EXPANDED_GARAGE_CABIN_BADGE") != "atlas"):
        return "cabin_badge"
    if component_kind == "wheel" and (name in WHEEL_ATLAS_SURFACES or name in RIM_LAYERS):
        return "wheel"
    if not exterior_like(component_kind, component):
        return None
    if name in ATLAS_PLASTIC_GLOSS or name in ("emblem", "badge", "liverybadge", "stripe_badge", "race_livery",
                                                  "race_livery_badge", DEFROST_SHEET, STRIPE_ART):
        return "body"
    if name.startswith(("grille1", "grille2")):
        return name[:7]
    if name == SHARED_FRAME:
        return "bumper_frame"
    if name in TINTED_LENSES or name == "reflector":
        return "lights"
    return None


# FM4 heater wires drawn as a sheet whose atlas alpha holds the lines (LEX_CT200h_11: dark copper colour, three
# thin lines in the nodamage_lod0 alpha): the atlas colour cut by its alpha, like the badge stickers.
DEFROST_SHEET = "defrost_sheet"


def cockpit_atlas_surface(label, component_kind, component):
    return (component_kind == "cockpit" and canonical(label, component_kind, component) in COCKPIT_ATLAS_GLOSS
            and not component.casefold().startswith(COCKPIT_EXTERIOR_PARTS))


def surface_binding(label, component_kind="", component=""):
    label = canonical(label, component_kind, component)
    name = label.casefold()
    part = component.casefold()
    def bind(member, purpose=MaterialUse.VISIBILITY, alpha=False, fidelity="shared_base", resolved=True,
             compatibility="native_shared_binding"):
        return SurfaceBinding(member+".materialbin", purpose, alpha, resolved, fidelity, compatibility)
    if component_kind == "brake" and name.startswith("rotor_"):
        from .fh4_rotor import MEMBERS
        if "brakes/" + name + ".materialbin" in MEMBERS.values():
            return bind("brakes/" + name, MaterialUse.RUNTIME, fidelity="native_rotor")
    if atlas_source(label, component_kind, component) == "cabin_badge":
        # FM4 cabin `badge` (base x env, no normal map) reads as a raised outline: the RUF horn-pad logo is
        # the pad colour with a light rim (owner, visual-53: a solid grey decal with the opaque atlas shader).
        # Alpha-tested sticker whose mask is only the inner rim of the atlas alpha (fh4_source_atlas, role
        # 'edge'); thin script (SX4/Integra console) is narrower than the rim and stays whole.
        # EXPANDED_GARAGE_CABIN_BADGE=atlas: the visual-53 opaque binding.
        # visual-57: the sticker shader bevels its opacity mask (raised-badge look): on a thin outline the bevel
        # lit the horizontal strokes white and the slanted ones dark (owner, visual-56). Opaque textured cabin
        # shader instead, with the logo filled by the surrounding pad colour and only the rim kept
        # (fh4_source_atlas role 'outline').
        # fix-08: opaque, the badge quad also drew the atlas around the logo, and the rough cabin shader added a
        # sky sheen FM4's base x env never had: the GUM_ApolloEnraged_12 horn showed a light-grey square under
        # the griffin, the AST_Vanquish_01 wings a ragged polygon rim (owner). Cut by the full atlas alpha with the
        # same outline fill. fix-08b: on m_002 (opacity mask on) the Vanquish wings vanished in game; the sticker
        # (alpha-tested, drawn in the cabin since visual-54) with the whole logo as mask, not the 2-texel rim.
        # EXPANDED_GARAGE_CABIN_BADGE=outline: the visual-57 opaque binding.
        if os.environ.get("EXPANDED_GARAGE_CABIN_BADGE") != "outline":
            return bind(EXTERIOR_STICKER, MaterialUse.FIDELITY, True, fidelity="source_cockpit_badge_cutout")
        return bind(COCKPIT_ATLAS_MATERIAL, MaterialUse.FIDELITY, fidelity="source_cockpit_badge_outline")
    if label.casefold() == CABIN_WOOD:
        return bind(COCKPIT_ATLAS_MATERIAL, MaterialUse.FIDELITY, fidelity="source_cockpit_wood")
    if cockpit_atlas_surface(label, component_kind, component):
        return bind(COCKPIT_ATLAS_MATERIAL, fidelity="source_cockpit_atlas")
    source = atlas_source(label, component_kind, component)
    if source == "body" and name == "stripe_badge":
        return bind(STRIPE_PAINT, MaterialUse.FIDELITY, True, fidelity="source_factory_stripe_mask")
    if source == "body" and name == STRIPE_ART:
        # The body atlas art that does not change with the paint (fh4.atlas_stripe_overlays): drawn from the
        # atlas, cut by its alpha, as the FM4 body shows it on every colour.
        return bind(EXTERIOR_STICKER, MaterialUse.FIDELITY, True, fidelity="source_factory_art")
    if source == "body" and name in ("race_livery", "race_livery_badge"):
        # FM4 race livery (fh4.race_livery): native race-car livery shell on the full-colour atlas; its decal
        # stickers (liveryBadge) on the atlas cut by its alpha.
        return bind(STRIPE_PAINT, MaterialUse.FIDELITY, True, fidelity="source_" + name)
    if source == "body" and name in ("emblem", "badge", "liverybadge", DEFROST_SHEET):
        # Integra "Type R" side and rear stickers are `badge` draws: the atlas alpha is the lettering (owner,
        # visual-51: white surround with the opaque badge shader).
        return bind(EXTERIOR_STICKER, MaterialUse.FIDELITY, True, fidelity="source_exterior_atlas_alpha")
    if source == "body" and component_kind == "brake":
        return bind(EXTERIOR_ATLAS_PLASTIC, MaterialUse.RUNTIME, fidelity="source_brake_atlas")
    if source == "body":
        return bind(EXTERIOR_ATLAS_PLASTIC, MaterialUse.FIDELITY, fidelity="source_exterior_atlas")
    if source == "bumper_frame":
        return bind(EXTERIOR_ATLAS_PLASTIC, MaterialUse.FIDELITY, fidelity="source_shared_bumper_frame")
    if source == "rotor0":
        return bind(EXTERIOR_ATLAS_PLASTIC, MaterialUse.RUNTIME, fidelity="source_shared_rotor0")
    if source in ("grille1", "grille2") and name in ("grille1", "grille2") and os.environ.get(
            "EXPANDED_GARAGE_GRILLE") != "alpha":
        # FM4 `grille1`/`grille2` draw the Shared tile's colour: grey wire, holes baked black (rgb 0 under alpha
        # 0); only the `_alpha` techniques cut the holes. Cut out, the Gallardo engine-bay mesh showed the
        # missing parts behind it (owner, 2026-12-08: opaque in FM4). Textured plastic, as the bumper frame.
        # EXPANDED_GARAGE_GRILLE=alpha: every grille alpha-tested, as before.
        return bind(EXTERIOR_ATLAS_PLASTIC, MaterialUse.FIDELITY, fidelity="source_grille_tile")
    if source in ("grille1", "grille2"):
        return bind(GRILLE_MESH, MaterialUse.FIDELITY, True, fidelity="source_grille_mask")
    if source == "wheel" and name in RIM_LAYERS:
        return bind(EXTERIOR_STICKER, MaterialUse.FIDELITY, True, fidelity="source_wheel_layer")
    if source == "wheel" and name in RIM_AB:
        return bind(RIM_AB[name][0], MaterialUse.RUNTIME, fidelity="source_wheel_paint_ab")
    if source == "wheel" and name in RIM_PAINT_SURFACES:
        return bind(RIM_PAINT, MaterialUse.RUNTIME, fidelity="source_wheel_paint")
    if source == "wheel" and name == "wheel_emblem" and os.environ.get("EXPANDED_GARAGE_WHEEL_EMBLEM") != "opaque":
        # Spoke stickers are quads over the rim (FM3 ACU_ForzaNSX_05 VOLK / RAYS: 4 triangles) whose atlas alpha is
        # the decal: letters and their white outline. Opaque they drew the light atlas ground as white boxes
        # (owner, fix02). The sticker cut by that alpha; EXPANDED_GARAGE_WHEEL_EMBLEM=opaque: as before.
        return bind(EXTERIOR_STICKER, MaterialUse.FIDELITY, True, fidelity="source_wheel_emblem_alpha")
    if source == "wheel":
        return bind(WHEEL_ATLAS, MaterialUse.RUNTIME, fidelity="source_wheel_atlas")
    if source == "lights" and name in TINTED_LENSES:
        return bind("exterior_glass/gls_colored", MaterialUse.EFFECT, True, "source_lamp_atlas_tint")
    if (exterior_like(component_kind, component) and name in ("textured_reflector", "reflector")
            and os.environ.get("EXPANDED_GARAGE_LAMP_TEXTURE") != "off"):
        # FM4 textured_reflector draws the lamp atlas (lights_LOD0.xds) through UV0: red bumper reflectors and
        # tail lamp backs, amber head lamp backs (SX4). Plain chrome showed them white (owner, showroom shots).
        # Badge shader with its diffuse on, pointed at the lamp atlas (fh4.lamp_texture_parameters).
        return bind(EXTERIOR_ATLAS_MATERIAL, MaterialUse.FIDELITY, fidelity="source_lamp_atlas")
    if exterior_like(component_kind, component) and name in EXTERIOR_ATLAS_GLOSS:
        return bind(EXTERIOR_ATLAS_MATERIAL, MaterialUse.FIDELITY, fidelity="source_exterior_atlas")
    if name == "body_dark":
        # Paint triangles on black body-atlas texels (fh4.dark_paint_split): FM4 paint x black atlas.
        return bind("wheelmaterials/paint_glossblack", MaterialUse.FIDELITY, fidelity="source_dark_paint")
    if name in {"body","body_2","body_3","paint","matte_colors","race_kit_red"}:
        return bind("exterior_misc/carpaint",MaterialUse.RUNTIME)
    if name in {"tire","tyre"}:
        return bind("genericassetmaterials/tiresidewall_a",MaterialUse.RUNTIME,fidelity="source_tread_texture_missing")
    # Native stock wheels (sampled LF wheel MatIs): inner_rim paint_matteblack (27 of 40), black backfacinggeo
    # (22 of 31), blur_lip specificuse/wheel_blur or wheel_blurlip (48 of 49), both translucent (bucket 28).
    if name == "inner_rim":
        return bind("wheelmaterials/paint_matteblack",MaterialUse.RUNTIME)
    if name == "wheel_black":
        return bind("specificuse/backfacinggeo",MaterialUse.RUNTIME)
    if name in ("blur_lip", "chrome_blur_lip"):
        return bind("specificuse/wheel_blurlip",MaterialUse.RUNTIME,True)
    if name in {"rim","outer_rim"}:
        return bind("wheelmaterials/aluminum_machined_satin",MaterialUse.RUNTIME)
    if name in ("blur_rim", "chrome_blur_rim"):
        # Native blurRim meshes: specificuse/wheel_blur, translucent (bucket 28), shown by the game at speed.
        return bind("specificuse/wheel_blur",MaterialUse.RUNTIME,True)
    if name in {"caliper","brake","rotor","hub","metal","drum",SHARED_BRAKE}:  # drum: FM3 CHE_Aveo5_09 rear drums
        return bind("brakes/metal",MaterialUse.RUNTIME)
    if name in LAMP_SURFACES:
        # FM4 lamp techniques glow through a native lit reflector whose MatI carries the light function
        # (fh4_model.lamp_parameters: head 71, tail+brake 69, reverse 1, turn 70).
        return bind("exterior_lights/lights_smooth_ch1",MaterialUse.EFFECT,fidelity="missing_lamp_glow_mask")
    if name in {"tail_light","tail_light_lod0","brake_light","detail_glass_red"}:
        # Red lens: native gls_colored with the donor's red tint parameters.
        return bind("exterior_glass/gls_colored",MaterialUse.EFFECT,True,"native_red_lens_tint")
    if name == TINTED_CLEAR_LENS:
        return bind("exterior_glass/gls_colored",MaterialUse.EFFECT,True,"source_lens_tint")
    if name in {"head_light","reverse_light","turn_light","head_light_lod0",
                "reverse_light_lod0","lights_glass","lights_gls_oldhead"} or name.startswith("detail_glass_"):
        return bind("exterior_glass/gls_clear",MaterialUse.EFFECT,True,"missing_optical_channels")
    if name == "black_glass":
        # FM4 paints window surrounds and pillar appliques with black_glass; native blackglass keeps its gloss
        # (owner, visual-33: the opaque plastic read matte; the showroom-only pillar polygons stay open).
        # EXPANDED_GARAGE_BLACK_GLASS=opaque: opaque plastic_mgl off the panes (experiment).
        variant = os.environ.get("EXPANDED_GARAGE_BLACK_GLASS", "gloss")
        if variant == "opaque" and not part.startswith("glass"):
            return bind("exterior_plastic/plastic_mgl",MaterialUse.FIDELITY,fidelity="opaque_black_glass_trim")
        # FM4 draws black_glass with its glass technique: a black surface with the pane's reflections. The
        # native frit shader (below) has none and read matte next to FM4 on every build since visual-33
        # (owner, comparison shots). paint_glossblack is the native opaque black under a clear coat
        # (carpaint_standard). Rejected in visual-29 for "facets" on the pillar that visual-33 traced to the
        # pane shadows, now gone. EXPANDED_GARAGE_BLACK_GLASS=native: the visual-40 native frit.
        # Pane models too: FM3 black_glass reflects on its own (CubeScale 0.53, Fresnel 0.4..1), and the frit
        # around the POR_CaymanS_06 windscreen read matte on blackglass (owner, wp01;
        # .scratch/fh4-cayman-autoshow-audit). EXPANDED_GARAGE_BLACK_GLASS=pane-native: blackglass there, as before.
        if variant == "gloss" or (variant == "pane-native" and not part.startswith("glass")):
            return bind("wheelmaterials/paint_glossblack",MaterialUse.FIDELITY,fidelity="glossy_black_glass_trim")
        # With =native (and pane models under =pane-native): native blackGlass, opaque (bucket 17) on the int_simplediffuse shader: no reflection of its own.
        # Natives get their gloss from the pane modelled ~2 mm over the frit; FM4 cars have no such pane,
        # and a generated one showed its outline (owner, visual-39), so the frit stays plain native.
        # Translucent, it showed the sunlit cabin through and read grey (owner, visual-33..38).
        # EXPANDED_GARAGE_BLACK_GLASS=translucent: the visual-27 translucent frit (bisection switch).
        return bind("specificuse/blackglass",MaterialUse.VISIBILITY,
                    os.environ.get("EXPANDED_GARAGE_BLACK_GLASS") == "translucent")
    if name in ("reserved", "light_reserved"):
        # FH1's spare lamp slot: geometry under a lights technique that no light function drives (R8 GT body
        # trim, Corvette and 500 bumpers). Drawn as an unlit reflector.
        return bind("exterior_metal/chrome", fidelity="source_reserved_lamp_unlit")
    if (component_kind == "cockpit" and part.startswith(("lexan", "glass"))
            and name in ("misc", "liverybadge", "race_livery_badge")):
        # Race-car polycarbonate side windows seen from the cabin (FM4 GT/LMP cars): `misc` is the pane,
        # `liverybadge` the decals printed on it.
        if name in ("liverybadge", "race_livery_badge"):   # FH1 HPD rally Fit: decals on the cabin glass
            return bind(EXTERIOR_STICKER, MaterialUse.FIDELITY, True, fidelity="source_cabin_lexan_decal")
        if name == "misc":
            return bind("interior_glass/gls_window_interior", MaterialUse.VISIBILITY, True)
    if name == "defrost_lines":
        return bind("interior_misc/defrostlines" if component_kind=="cockpit" else "exterior_misc/defrostlines",
                    MaterialUse.FIDELITY,True)
    if name in {"glass","window"} and component_kind == "cockpit" and not part.startswith("glass"):
        # Cabin glass off the windows is the instrument cover (SX4 `interior`): natives use gls_clear (13 of 17
        # sampled gauge-cluster glasses); the window shader drew road dust over the dials (owner, visual-42).
        return bind("interior_glass/gls_clear",MaterialUse.VISIBILITY,True)
    if name in {"glass","window"}:
        # Native glazing by pane: windscreen, rear screen, side windows; cabin side uses interior variants.
        if component_kind == "cockpit":
            member = "interior_glass/gls_windsheild_interior" if part == "glassf" else "interior_glass/gls_window_interior"
        elif part == "glassf":
            member = "exterior_glass/gls_windsheild"
        elif part == "glassr" and os.environ.get("EXPANDED_GARAGE_REAR_GLASS") == "native":
            member = "exterior_glass/gls_rearglass"
        elif part == "glassr":
            # FM4 draws every pane with one `window` technique (one tint); gls_rearglass carries no tint
            # parameter and the rear screen read lighter than the side glass (owner, visual-30).
            member = "exterior_glass/gls_window"
        elif part.startswith("glass") and not part.endswith(("hl","tl")):
            member = "exterior_glass/gls_window"
        else:
            member = "exterior_glass/gls_clear"
        return bind(member,MaterialUse.VISIBILITY,True)
    if (component_kind == "cockpit" and not part.startswith(COCKPIT_EXTERIOR_PARTS)
            and ("chrome" in name or name == "badge")):
        # Native cabins use interior_metal/chrome (68 of the chrome/metal MatIs in 30 sampled interiors);
        # the exterior chrome shader mirrored the showroom light strips as black bands (owner, visual-27).
        # FM4 cockpit_chrome reflects dimly (CubeScale 0.3, ChromeAmbientScale 0.02): satin, not mirror.
        return bind("interior_metal/chrome_satin")
    if name in {"badge","emblem","wheel_emblem"}:
        return bind("exterior_metal/chrome",MaterialUse.FIDELITY,fidelity="missing_source_emblem_texture")
    if name == "gauge_backing":
        # Native gauge clusters lay the alpha-tested symbols over an opaque plastic face.
        return bind("interior_plastic/plastic")
    if name == "gauge_needle":
        return bind("interior_misc/gauge_needle",MaterialUse.EFFECT,fidelity="missing_source_needle_texture")
    if name == "gauge_emissive":
        # Dial faces: native int_gauges with the car's own dial texture (fh4.gauge_texture_parameters).
        return bind("interior_misc/int_gauges",MaterialUse.EFFECT,fidelity="source_dial_texture")
    if name == "digital_gauge_live":
        # Native digital displays (502 cars): specificuse/digitalgauge shows the car's UI/<car>.xaml page through
        # TEXCOORD2; fh4_live_dash builds the page from the FM4 dash scene.
        return bind("specificuse/digitalgauge", MaterialUse.EFFECT, fidelity="source_dash_scene_live_page")
    if name == "digital_gauge_unlit":
        return bind("interior_plastic/plastic",fidelity="digital_dash_without_scene")
    if name == "digital_gauge":
        # int_symbols_emissive without a texture showed the game's Forza-logo placeholder (owner, visual-61: Prius,
        # Leaf, PTG BMW). FM4 digital dashes are not in the cabin atlas: digitalgauge/dash_<car>.bgf/.bsg/.fbf is a
        # vector scene composed at runtime from sprite .xds pieces into the screen's own 0..1 UV space. A static frame
        # of it goes on the dial shader (fh4_digital_dash); cars without a dash scene get a dark display
        # (fh4.make_models). EXPANDED_GARAGE_DIGITAL_GAUGE=symbols: the old binding.
        if os.environ.get("EXPANDED_GARAGE_DIGITAL_GAUGE") != "symbols":
            return bind("interior_misc/int_gauges",MaterialUse.EFFECT,fidelity="source_digital_dash_frame")
        return bind("interior_misc/int_symbols_emissive",MaterialUse.EFFECT,fidelity="missing_instrument_emissive_texture")
    if name in MIRROR_SURFACES and os.environ.get("EXPANDED_GARAGE_MIRRORS") != "chrome":
        # FM4 mirrorLeft/Right/Middle are the mirror glass. Bound to chrome they showed the blurred environment
        # cube, not the view behind (owner, visual-52). Native mirror materials draw the rear-view render target
        # through UV0 spread 0..1 over the glass (fh4.mirror_uv).
        return bind(MIRROR_SURFACES[name], MaterialUse.EFFECT, fidelity="native_mirror_target")
    if "chrome" in name or name.startswith("mirror") or "reflector" in name:
        return bind("exterior_metal/chrome")
    if "leather" in name:
        return bind("interior_leather/leather_mgl")
    if name in {"cloth","headliner","carpet","bump_stitching"}:
        return bind("interior_fabric/fabric_001")
    if "carbon" in name:
        return bind("exterior_misc/carbonfiber_flat")
    if name in {"frame","bottom","undercarriage","bumper_frame"}:
        return bind("specificuse/undercarriage")
    if name in {"rubber","rubber_trim","weatherstrip"}:
        return bind("exterior_misc/rubbertrim")
    if name.startswith("grille"):
        return bind("exterior_metal/metal_radiator",fidelity="missing_grille_mask")
    # FM `black` is the void behind vents and grilles that fakes depth. On the glossy exterior plastic it shone
    # and took the weather layer: snow settled inside the Cayman side intakes (owner, phase 16). Native cars use
    # specificuse/zeroblack (simplediffuse shader: no gloss, normals or weather) on 814 exterior models
    # (engine and trunk bays). EXPANDED_GARAGE_VOID_BLACK=plastic: the glossy plastic binding.
    if (name == "black" and component_kind in ("exterior", "wheel", "brake")
            and os.environ.get("EXPANDED_GARAGE_VOID_BLACK") != "plastic"):
        return bind("specificuse/zeroblack", fidelity="source_void_black")
    if name in {"black","interior","plastic","plastic2","bump_plastic","bump_plastic2"}:
        return bind("interior_plastic/plastic" if component_kind=="cockpit" else "exterior_plastic/plastic_smooth")
    if name in {"wood","mottled"}:
        return bind("interior_plastic/plastic_mgl",MaterialUse.FIDELITY,fidelity="missing_finish")
    # FM4 catch-all names lose the surface subtype. Apply the native base pass only
    # where the component provides positive evidence about its visible surface.
    if name == "solid" and component_kind == "cockpit":
        if part in {"seatl","seatr"}:
            return bind("interior_fabric/fabric_001",fidelity="source_seat_finish_unresolved",
                        compatibility="trial-compatible")
        if part == "interior":
            return bind("interior_plastic/plastic",fidelity="source_cabin_surface_mix_unresolved",
                        compatibility="trial-compatible")
    if name == "misc" and component_kind == "exterior":
        if part.startswith(("body","hood","trunk","bumper","tailgate")):
            return bind("exterior_misc/carpaint",fidelity="source_mixed_panel_finish_unresolved",
                        compatibility="trial-compatible")
        if part.startswith("exhaust"):
            return bind("exterior_metal/chrome",fidelity="source_exhaust_finish_unresolved",
                        compatibility="trial-compatible")
    if name == "misc" and component_kind == "cockpit" and part in ("interior", "steering_wheel"):
        # FM2 cabin shells (DOD_77_ViperACR_05, POR_23_911GT3RSR_04) and wheel (PEU_908_DLC2): mixed trim.
        return bind("interior_plastic/plastic",fidelity="source_cabin_surface_mix_unresolved",
                    compatibility="trial-compatible")
    if name == "misc" and component_kind == "cockpit" and part.startswith("hood"):
        return bind("exterior_misc/carpaint",fidelity="source_cockpit_hood_finish_unresolved",
                    compatibility="trial-compatible")
    # Default (`Material__N`) and stray LOD-named (`LOD1`: FM3 TOY_35_Supra_04 bumperFrameF LOD5) materials.
    if re.fullmatch(r"material__\d+|lod\d+", name) and component_kind == "exterior" and part.startswith(("body", "bumper")):
        # 3ds Max default material left on a few far-LOD body triangles (FM3 SAL_11_S7R_02: 14-22 per LOD).
        return bind("exterior_misc/carpaint",fidelity="source_default_material_unresolved",
                    compatibility="trial-compatible")
    if name == "misc" and component_kind == "brake" and part.startswith(("caliper","rotor")):
        return bind("brakes/metal",MaterialUse.RUNTIME,fidelity="source_brake_finish_unresolved",
                    compatibility="trial-compatible")
    # Explicit opaque preview binding with no drive qualification for an unclassified visible surface.
    return bind("exterior_plastic/plastic_smooth",resolved=False,fidelity="unclassified_source_surface",
                compatibility="unclassified")
