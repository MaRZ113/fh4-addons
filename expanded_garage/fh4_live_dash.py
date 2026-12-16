"""Live FM4 digital dashboards as native FH4 UI pages (UI/<car>.xaml).

Native digital displays (502 cars) are not textures: the game renders the car's `UI/<MediaName>.xaml` page
(a 1280x720 canvas) into a target that `specificuse/digitalgauge.materialbin` (no MTPR records) shows through
the display mesh's TEXCOORD2 (0..1 = the whole canvas). Values come from bindings: FastTextBlock
`Text="{Binding Speed|Gear|Odometer|TripMeter|Time|ExternalTemp|...}"` and storyboards driven by
`<local:StoryboardController SeekPct="{Binding Tach|Fuel}" .../>` (1 s timelines, SeekPct 0..1); images are
`Source="game:/media/cars/<car>/UI/Textures/<x>.png"` stored as `UI/Textures/<x>.swatchbin` (one TXCB chunk,
88-byte TXCH, raw premultiplied RGBA, colour profile 2).

FM4 dash scenes are 1280x720 too, and the dsfforza renderer draws them in any state. The page is built from
renders of the car's own scene:
- background: the scene at rest with the live readouts blank and the meters empty;
- each meter bound to an FH4 value (METER_TACH and METER_SHIFT_LIGHTS -> Tach, METER_FUEL -> Fuel): STEPS
  renders along its range; each step's changed pixels become one image, shown on its slice of the storyboard;
- each live text element: a FastTextBlock in the nearest FH4 dash font, sized and placed from a render of '8'
  (font digit heights and ascents decoded from media/ui/Fonts.zip), in the element's colour and alignment.
EXPANDED_GARAGE_LIVE_DASH=off: the static frame on the dial material as before.
"""

import os
import re
import struct
import tempfile
from pathlib import Path

import numpy as np

STEPS = 20
WIDTH, HEIGHT = 1280, 720
DIGITAL_GAUGE = "specificuse/digitalgauge.materialbin"
# FM4 contract key -> (FH4 binding, sample text used to measure the element)
TEXTS = {
    "TEXT_SPEED": ("Speed", "188"), "TEXT_GEAR": ("Gear", "8"), "TEXT_ODOMETER": ("Odometer", "88888"),
    "TRIP": ("TripMeter", "88.8"), "TEXT_CLOCK": ("Time", "12:00"), "TEXT_EXT_TEMP": ("ExternalTemp", "88"),
    "TEXT_TACH": ("TachText", "8888"), "TEXT_FUEL": ("FuelText", "88"), "TEXT_BOOST": ("BoostText", "8.8"),
    "PLACE": ("CurPlace", "8"), "PLACE_OF": ("MaxPlaces", "8"), "TEXT_CURRENT_LAP": ("LapMin", "8"),
    "TEXT_MAX_LAPS": ("LapMax", "8"), "TEXT_CURRENT_LAP_TIME": ("CurLapTime", "8:88.888"),
    "TEXT_LAST_LAP_TIME": ("LastLapTime", "8:88.888"), "TEXT_BEST_LAP_TIME": ("BestLapTime", "8:88.888"),
}
METERS = {"METER_TACH": "Tach", "METER_SHIFT_LIGHTS": "Tach", "METER_FUEL": "Fuel"}
# FH4 dash fonts (XAML name): ('8' digit top in em, ascent in em), from media/ui/Fonts.zip .vfont/.vfont0.
FONTS = {"DG1_Arial": (0.7588, 0.9053), "DG2_LCD": (0.8374, 0.851), "Moire": (0.7671, 0.96),
         "DG5_QuartzMS": (0.7153, 0.9277), "DG4_PF_Ronda_Seven": (0.9033, 0.95)}
SEGMENT_HINTS = ("lcd", "digit", "seg", "quartz", "led", "dot", "7")
CONFIG_FLAGS = {"TEXT_CLOCK": "HasClock", "TEXT_EXT_TEMP": "HasExternalTemp", "TEXT_ODOMETER": "HasTextOdometer",
                "TEXT_TACH": "HasTextTach", "TEXT_FUEL": "HasTextFuel", "TEXT_BOOST": "HasTextBoost",
                "METER_SHIFT_LIGHTS": "HasShiftLights", "PLACE": "HasLapPlaceInfo"}


FM4_FONTS = {"dg1": "DG1_Arial", "dg2": "DG2_LCD", "dg3": "Moire", "moire": "Moire", "dg4": "DG4_PF_Ronda_Seven",
             "dg5": "DG5_QuartzMS"}


def _font(fm4_name):
    """FM4 dash scenes use the same DG1..DG5 dash fonts as FH4 (`dg5_quartzms`, `dg2_lcd bold`)."""
    name = (fm4_name or "").casefold()
    for prefix, font in FM4_FONTS.items():
        if name.startswith(prefix):
            return font
    return "DG5_QuartzMS" if any(k in name for k in SEGMENT_HINTS) else "DG1_Arial"


class Scene:
    def __init__(self, dash, scene_module, tach_max):
        self.dash, self.ds, self.tach_max = dash, scene_module, tach_max
        self.texts = {k: dash.bound(k) for k in TEXTS if dash.bound(k) is not None}
        self.meters = {k: dash.bound(k) for k in METERS if dash.bound(k) is not None}
        self.gear = dash.bound("METER_GEAR")
        self.gears = int(dash.number("GEAR_COUNT") or 6)

    def state(self, rpm=0.0, fuel=0.0, texts=None, gear=""):
        d = self.dash
        d.text_override.clear()
        d.apply_state(0.0, rpm, gear, fuel=fuel, tach_max_default=self.tach_max)
        for key in self.texts:
            d.text(key, (texts or {}).get(key, ""))

    def render(self, keep=None, alpha=False):
        image = self.ds.render(self.dash, width=WIDTH, keep=keep, alpha=alpha)
        return np.asarray(image.convert("RGBA"), dtype=np.uint8).copy()


def _bbox(mask):
    ys, xs = np.nonzero(mask)
    if not len(xs):
        return None
    return int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1


def measure_text(scene, key):
    """(left, top, right, bottom of '8', colour RGB, FM4 font, halign) of a text element."""
    element = scene.texts[key]
    scene.state(texts={key: "8"})
    layer = scene.render(keep=lambda i: i == element, alpha=True)
    box = _bbox(layer[..., 3] > 76)
    if box is None:
        return None
    solid = layer[..., 3] > 128
    colour = np.median(layer[solid][:, :3], axis=0) if solid.any() else np.array([255, 255, 255])
    o = scene.dash.objs.get(scene.dash.E[element].id)
    props = o.props if o is not None else {}
    return box, colour, props.get("font"), int(props.get("halign", 0) or 0)


def meter_steps(scene, binding, base):
    """[(threshold, left, top, RGBA crop)]: what the meters on `binding` newly light at each of STEPS points of
    their range. Incremental: a layer stays on above its threshold (bars fill cumulatively), so each crop holds
    only its own segment (20 full-size steps of the M3 GTR bar and shift lights were 15 MB)."""
    keys = [k for k, b in METERS.items() if b == binding and k in scene.meters]
    if not keys:
        return []
    out, previous = [], base
    for k in range(1, STEPS + 1):
        f = (k - 0.5) / STEPS
        if binding == "Tach":
            scene.state(rpm=f * scene.tach_max)
        else:
            scene.state(fuel=f)
        image = scene.render()
        changed = np.abs(image[..., :3].astype(np.int16) - previous[..., :3]).max(axis=-1) > 12
        previous = image
        box = _bbox(changed)
        if box is None:
            continue
        x0, y0, x1, y1 = box
        x0, y0, x1, y1 = max(0, x0 - 2), max(0, y0 - 2), min(WIDTH, x1 + 2), min(HEIGHT, y1 + 2)
        mask = changed[y0:y1, x0:x1]
        # Grow the mask a texel so antialiased edges of lit segments keep their rim.
        grown = mask.copy()
        grown[1:] |= mask[:-1]
        grown[:-1] |= mask[1:]
        grown[:, 1:] |= mask[:, :-1]
        grown[:, :-1] |= mask[:, 1:]
        crop = image[y0:y1, x0:x1].copy()
        crop[..., 3] = np.where(grown, 255, 0)
        out.append(((k - 1) / STEPS, x0, y0, crop))
    return out


def gear_plateaus(scene, renders, samples=281):
    """[(gear, fraction)] of a PROGRESS gear slide read off its steady steps: R, N, 1..n (n + 2 steps), N, 1..n
    (n + 1) or 1..n; None for named slides or another count."""
    dash = scene.dash
    if [s["name"] for s in dash.slides.get(scene.gear, [])] != ["Master Slide", "PROGRESS"]:
        return None
    region = np.ptp(np.stack([r[..., :3] for r in renders]).astype(np.int16), axis=0).max(axis=-1) > 12
    box = _bbox(region)
    if box is None:
        return None
    x0, y0, x1, y1 = box
    frames = []
    scene.state()
    for f in np.linspace(0.0, 1.0, samples):
        dash.set_slide(scene.gear, "PROGRESS", frac=float(f))
        frames.append(scene.render()[y0:y1, x0:x1, :3].astype(np.int16))
    steady = [i for i in range(1, samples - 1)
              if np.abs(frames[i] - frames[i - 1]).max() <= 4 and np.abs(frames[i + 1] - frames[i]).max() <= 4]
    runs, run = [], []
    for i in steady:
        if run and i != run[-1] + 1:
            runs.append(run)
            run = []
        run.append(i)
    if run:
        runs.append(run)
    # The ends hold too: a step at 0 or 1 has only one neighbour inside the slide.
    if np.abs(frames[1] - frames[0]).max() <= 4 and (not runs or runs[0][0] > 1):
        runs.insert(0, [0])
    if np.abs(frames[-1] - frames[-2]).max() <= 4 and (not runs or runs[-1][-1] < samples - 2):
        runs.append([samples - 1])
    centres = [float(np.linspace(0.0, 1.0, samples)[r[len(r) // 2]]) for r in runs]
    n = scene.gears
    names = {n + 2: [-1, 0, *range(1, n + 1)], n + 1: [0, *range(1, n + 1)], n: list(range(1, n + 1))}.get(len(centres))
    return list(zip(names, centres)) if names else None


def keyed_gears(scene):
    """Read authored 100 ms R/N/forward stops, including a last-frame-only highlight.

    TT has one forward indicator. Cayenne has six and also lights D over all
    forward gears. In both, the last key has no plateau to detect from frames.
    Require the complete run of highlight onsets before interpreting the slide.
    """
    d, n = scene.dash, scene.gears
    slides = d.slides.get(scene.gear, ())
    if [s["name"] for s in slides] != ["Master Slide", "PROGRESS"]:
        return None
    slide = slides[1]
    duration = slide.get("dur")
    if not 1 <= n <= 12 or duration != 100 * (n + 1) or slide.get("start", 0):
        return None
    onsets = set()
    for entry in slide["entries"]:
        for _, index in entry["tracks"]:
            track = d.bgf["tracks"][index]
            if track["prop"] != 26329877:  # Anark opacity
                continue
            onset = next((k[0] for k in track["keys"] if k[1] >= 99), None)
            if onset is not None:
                onsets.add(onset)
    if onsets != set(range(0, duration + 1, 100)):
        return None
    return [(g, (g + 1) / (n + 1)) for g in range(-1, n + 1)]


def gear_pictures(scene, base):
    """[(gear, left, top, RGBA crop)] of a gear-picture meter (METER_GEAR: LAM_Gallardo_05 lights the gear in a
    1-6 strip), and `base` with that strip unlit. Each gear is rendered; the per-pixel minimum over the gears is
    the unlit strip, a gear's picture is what it lights above that. The base frame showed gear 1 lit for good
    (owner, fix03). Keep N and R where the scene supplies them."""
    if scene.gear is None or os.environ.get("EXPANDED_GARAGE_LIVE_GEAR") == "off":
        return []
    plateaus = keyed_gears(scene)
    if not plateaus:
        renders = []
        for gear in range(1, scene.gears + 1):
            scene.state(gear=str(gear))
            renders.append(scene.render())
        plateaus = gear_plateaus(scene, renders)
    if plateaus:
        # The symbols of the PROGRESS slide (AST_Vanquish_01: R, N, 1-6 on 8 steps of a dot-matrix with fades) at
        # their own steps; (gear - 1) / (n - 1) of the scene reader read one gear back and had no R (owner, fix04).
        gears, renders = [], []
        for gear, fraction in plateaus:
            scene.state()
            scene.dash.set_slide(scene.gear, "PROGRESS", frac=fraction)
            renders.append(scene.render())
            gears.append(gear)
    else:
        gears = list(range(1, scene.gears + 1))
    unlit = np.min(np.stack(renders), axis=0)
    out, lit = [], np.zeros(base.shape[:2], bool)
    for gear, image in zip(gears, renders):
        changed = np.abs(image[..., :3].astype(np.int16) - unlit[..., :3]).max(axis=-1) > 12
        box = _bbox(changed)
        if box is None:
            continue
        lit |= changed
        x0, y0, x1, y1 = box
        x0, y0, x1, y1 = max(0, x0 - 2), max(0, y0 - 2), min(WIDTH, x1 + 2), min(HEIGHT, y1 + 2)
        mask = changed[y0:y1, x0:x1]
        grown = mask.copy()
        grown[1:] |= mask[:-1]
        grown[:-1] |= mask[1:]
        grown[:, 1:] |= mask[:, :-1]
        grown[:, :-1] |= mask[:, 1:]
        crop = image[y0:y1, x0:x1].copy()
        crop[..., 3] = np.where(grown, 255, 0)
        out.append((gear, x0, y0, crop))
    if out:
        grown = lit.copy()
        grown[1:] |= lit[:-1]
        grown[:-1] |= lit[1:]
        grown[:, 1:] |= lit[:, :-1]
        grown[:, :-1] |= lit[:, 1:]
        base[grown, :3] = unlit[grown, :3]
    return out


def _window(lo, hi):
    """Opacity 1 on [lo, hi) of the 1 s timeline, 0 elsewhere (the native AnalogGear storyboards)."""
    def t(x):
        return f"0:0:{min(max(x, 0.0), 1.0):.3f}"
    keys = [("0", 1.0)] if lo <= 0 else [("0", 0.0), (t(lo - 0.002), 0.0), (t(lo), 1.0)]
    keys += [("0:0:1", 1.0)] if hi >= 1.0 else [(t(hi - 0.002), 1.0), (t(hi), 0.0), ("0:0:1", 0.0)]
    return "".join(f'\n\t\t\t\t<EasingDoubleKeyFrame KeyTime="{k}" Value="{v:g}"/>' for k, v in keys)


def ui_swatch(width, height, rgba):
    """Native UI swatch: one TXCB chunk, raw premultiplied RGBA, TXCH colour profile 2."""
    from . import fh4_model
    pixels = np.asarray(rgba, np.uint8).reshape(-1, 4).copy()
    pixels[:, :3] = (pixels[:, :3].astype(np.uint16) * pixels[:, 3:].astype(np.uint16) + 127) // 255
    header = bytearray(bytes.fromhex(
        "380000005000000000000000000000000000000000000001eb000000ea00000001000000010001020000000000000000"
        "000000000000000040000000440000000d0000004c000000ffffffff385b030000000000ffffffff"))
    struct.pack_into("<II", header, 24, width, height)
    struct.pack_into("<I", header, 76, width * height * 4)
    return fh4_model.bundle([fh4_model.Chunk("TXCB", (0, 0), pixels.tobytes(), (("TXCH", 0, bytes(header)),))])


def _colour(rgb):
    r, g, b = (int(round(float(c))) for c in rgb)
    return f"#FF{r:02X}{g:02X}{b:02X}"


def _keys(lo):
    """Opacity 0 below `lo` of the 1 s timeline, 1 from there on (native steps: two keys 2 ms apart)."""
    def t(x):
        return f"0:0:{min(max(x, 0.0), 1.0):.3f}"
    keys = [("0", 1.0)] if lo <= 0 else [("0", 0.0), (t(lo - 0.002), 0.0), (t(lo), 1.0)]
    keys.append(("0:0:1", 1.0))
    return "".join(f'\n\t\t\t\t<EasingDoubleKeyFrame KeyTime="{k}" Value="{v:g}"/>' for k, v in keys)


METRIC_ART = re.compile(r"(?:^|_)(?:kmh|kph|km|kmph)(?:_|\.|$)")
IMPERIAL_ART = re.compile(r"(?:^|_)mph(?:_|\.|$)")


def unit_flags(names):
    """DigitalGaugeConfig unit attributes from the scene's label art: a scene drawing km/h or km labels
    (FM3 Cayman: por_996gt3_04_txt_kmh, hon_18_nsx_05_txt_km) and no mph label is metric. With the US flags its
    speed read in mph and the temperature in Fahrenheit under km/h and degree C labels (owner). Otherwise, and
    with EXPANDED_GARAGE_DASH_UNITS=imperial, the US flags as before."""
    names = [name.casefold() for name in names]
    metric = (os.environ.get("EXPANDED_GARAGE_DASH_UNITS") != "imperial"
              and any(METRIC_ART.search(n) for n in names) and not any(IMPERIAL_ART.search(n) for n in names))
    value = "False" if metric else "True"
    # Pressure stays psi: with UsePsi="False" and the page's 0..0 boost range the FM3 Cayman page showed no text
    # at all (owner, cayman-13); native metric pages that use bar carry a boost range (ALF_8C_08 1..13), and the
    # commonest native metric set (70 cars: ALF_Giulia_16, AUD_RS3_11) is km/h and degrees C with psi.
    return f'UseDegreesF="{value}" UseMPH="{value}" UsePsi="True"'


def page(alias, scene, units=unit_flags(())):
    """({member: bytes}, summary) of the UI page for the car, or ({}, None) without anything live."""
    if not scene.texts and not scene.meters and scene.gear is None:
        return {}, None
    scene.state()
    base = scene.render()
    base[..., 3] = 255
    gears = gear_pictures(scene, base)
    members, images, boards, controllers, texts = {}, [], [], [], []
    folder = f"game:/media/cars/{alias}/UI/Textures/"

    def image(name, rgba, left, top):
        h, w = rgba.shape[:2]
        members[f"UI/Textures/{alias}_{name}.swatchbin"] = ui_swatch(w, h, rgba)
        images.append(f'\t\t<Image x:Name="{name}" Canvas.Left="{left}" Canvas.Top="{top}" Width="{w}" '
                      f'Height="{h}" Stretch="Fill" Source="{folder}{alias}_{name}.png"/>')

    image("Dash_Base", base, 0, 0)
    summary = {"texts": {}, "meters": {}}
    # A single drive indicator stays on for every forward gear.
    min_gear, max_gear = (-1, 8 if scene.gears == 1 else scene.gears) if gears else (0, 8)
    if gears:
        # Native AnalogGear = (gear - MinGear) / (MaxGear - MinGear): R, N, 1..n on equal slices (ARM_GurkhaFF_14).
        span = max_gear - min_gear
        animations = []
        for gear, left, top, crop in gears:
            name = {-1: "Gear_R", 0: "Gear_N"}.get(gear, f"Gear_{gear}")
            image(name, crop, left, top)
            images[-1] = images[-1].replace("/>", ' Opacity="0"/>')
            centre = (gear - min_gear) / span
            lo, hi = centre - 0.5 / span, (1.0 if gear == scene.gears else centre + 0.5 / span)
            animations.append(f'\t\t\t<DoubleAnimationUsingKeyFrames Storyboard.TargetProperty="(UIElement.Opacity)" '
                              f'Storyboard.TargetName="{name}">{_window(lo, hi)}\n\t\t\t</DoubleAnimationUsingKeyFrames>')
        boards.append('\t\t<Storyboard x:Key="Gear Pictures">\n' + "\n".join(animations) + "\n\t\t</Storyboard>")
        controllers.append('\t\t<local:StoryboardController SeekPct="{Binding AnalogGear}" '
                           'Target="{StaticResource Gear Pictures}"/>')
        summary["meters"]["AnalogGear"] = {"gears": [g for g, *_ in gears]}
    for binding in ("Tach", "Fuel"):
        steps = meter_steps(scene, binding, base)
        if not steps:
            continue
        animations = []
        for i, (lo, left, top, crop) in enumerate(steps):
            name = f"{binding}_{i:02d}"
            image(name, crop, left, top)
            images[-1] = images[-1].replace("/>", ' Opacity="0"/>')
            animations.append(f'\t\t\t<DoubleAnimationUsingKeyFrames Storyboard.TargetProperty="(UIElement.Opacity)" '
                              f'Storyboard.TargetName="{name}">{_keys(lo)}\n\t\t\t</DoubleAnimationUsingKeyFrames>')
        boards.append(f'\t\t<Storyboard x:Key="{binding} Steps">\n' + "\n".join(animations) + "\n\t\t</Storyboard>")
        controllers.append(f'\t\t<local:StoryboardController SeekPct="{{Binding {binding}}}" '
                           f'Target="{{StaticResource {binding} Steps}}"/>')
        summary["meters"][binding] = {"steps": len(steps), "pixels": int(sum(c.shape[0] * c.shape[1] for *_, c in steps))}
    for key in scene.texts:
        measured = measure_text(scene, key)
        if measured is None:
            continue
        (x0, y0, x1, y1), colour, fm4_font, halign = measured
        font = _font(fm4_font)
        top_em, ascent = FONTS[font]
        size = (y1 - y0) / top_em
        top = y0 - (ascent - top_em) * size
        binding, sample = TEXTS[key]
        width = max(len(sample), 3) * 0.75 * size + 0.2 * size
        alignment = {0: "Left", 1: "Center", 2: "Right"}.get(halign, "Left")
        left = {"Left": x0 - 0.05 * size, "Center": (x0 + x1) / 2 - width / 2, "Right": x1 + 0.05 * size - width}[alignment]
        texts.append(f'\t\t<local:FastTextBlock x:Name="Text_{binding}" Canvas.Left="{left:.1f}" Canvas.Top="{top:.1f}" '
                     f'Width="{width:.1f}" FontSize="{size:.2f}" FontFamily="{font}" Foreground="{_colour(colour)}" '
                     f'TextAlignment="{alignment}" Text="{{Binding {binding}}}"/>')
        summary["texts"][key] = {"binding": binding, "font": font, "fm4_font": fm4_font, "size": round(size, 1),
                                 "box": [x0, y0, x1, y1]}
    flags = {flag: "True" if (key in scene.texts or key in scene.meters) else "False"
             for key, flag in CONFIG_FLAGS.items()}
    config = " ".join(f'{k}="{v}"' for k, v in flags.items())
    xaml = f'''<Page
\txmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation"
\txmlns:x="http://schemas.microsoft.com/winfx/2006/xaml"
\txmlns:d="http://schemas.microsoft.com/expression/blend/2008"
\txmlns:System="clr-namespace:System;assembly=mscorlib"
\txmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"
\txmlns:local="clr-namespace:ForzaUI"
\tmc:Ignorable="d"
\tx:Class="ForzaUI.{alias}">
\t<Page.Resources>
\t\t<local:DigitalGaugeConfig x:Key="Config" {config} {units} MaxBoost="0" MinBoost="0" MaxSpeed="{int(scene.dash.number("SPEED_MAX") or 160)}" HasAbsLight="False" HasStmLight="False" HasTcsLight="False" HasGAccelX="False" HasGAccelY="False" HasTextGAccel="False" MaxFuel="100" MinGear="{min_gear}" MaxGear="{max_gear}" MaxRpm="{int(scene.tach_max)}"></local:DigitalGaugeConfig>
{chr(10).join(boards)}
\t</Page.Resources>
\t<Canvas x:Name="LayoutRoot" Background="Black" Width="{WIDTH}" Height="{HEIGHT}">
{chr(10).join(images)}
{chr(10).join(texts)}
{chr(10).join(controllers)}
\t</Canvas>
</Page>
'''
    members[f"UI/{alias}.xaml"] = xaml.encode("utf-8")
    return members, summary


def build(root, ir, alias, tach_max):
    """({member: bytes}, summary) for the car's live dash page, or ({}, None)."""
    if os.environ.get("EXPANDED_GARAGE_LIVE_DASH") == "off":
        return {}, None
    from . import fh4_digital_dash as D
    files = D.dash_files(root, ir)
    if not any(name.casefold().endswith(".bgf") for name in files):
        return {}, None
    media = D.dash_media()
    if media is None:
        return {}, None
    D._driversf()
    from dsfforza.convert import dash_scene
    with tempfile.TemporaryDirectory(prefix="live-dash-") as tmp:
        folder = Path(tmp)
        for name, path in files.items():
            (folder / name).write_bytes(path.read_bytes())
        dash = dash_scene.Dash(folder, media)
        scene = Scene(dash, dash_scene, float(dash.number("TACH_MAX") or tach_max))
        # FM4 scenes name their label art as scene objects (POR_997GT3RS_07: POR_996GT3_04_TXT_KMH.TGA, TXT_KM;
        # LAM_008_Gallardo_11: DASH_MFD_SQUARE_TEXT_MPH.TGA), with no sprite files beside the scene: the page kept the
        # US flags and read mph under km/h labels (owner, fix-09). EXPANDED_GARAGE_DASH_UNITS=files: files only.
        # The sprite files decide when they carry unit art: AST_Rapide_10 ships km/h sprites and also keeps a
        # TXT_MPH scene object (both labels in one scene); the objects alone flipped it to mph.
        names = list(files)
        if (os.environ.get("EXPANDED_GARAGE_DASH_UNITS") != "files"
                and not any(METRIC_ART.search(n.casefold()) or IMPERIAL_ART.search(n.casefold()) for n in names)):
            names += [o.name for o in dash.objs.values() if o.name]
        return page(alias, scene, unit_flags(names))
