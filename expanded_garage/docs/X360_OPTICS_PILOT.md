# Xbox 360 headlamp and wheel material pilot

Base: a6ce810. Scope: FM2, FM3, FM4 and FH1. This is an offline two-car pilot.

* Select transparent detail_glass_clear on outward front glassLHL/RHL or lexan equivalents only. Require at least 16 triangles and an RGB channel standard deviation of 24 within the LOD group. A separate neutral transmission map uses the 10th and 90th luminance percentiles with a minimum span. The 0.62–0.98 range and 0.08 linear opacity input are conservative trial values. Keep glow and detail opacity black and the normal flat. Do not infer output opacity from a single input.
* Keep rear pooling independent. Preserve plain covers, tinted signals and internal optics. EXPANDED_GARAGE_FRONT_DETAIL=off restores the previous selection.
* Sample rim_bump_metal on its own UV island for the native paint colour override. Start from FM4 Tire/Normal.xml PaintScale 0.5 and honour wheel-local overrides. EXPANDED_GARAGE_BUMP_PAINT=off disables this path. No new overlay, normal reconstruction or geometry change.

Both the baseline and candidate passed fleet verification for FOR_Pinto_71 (12193) and POR_31_911GT3RSR_05 (12339). Pinto gained four lens maps and one opacity map. The Porsche WheelLF now carries linear RGB (0.2442, 0.1465, 0.0521) on the special section. The former unused diffuse swatch was omitted. The focused suite ran 68 tests with one skip.

Pending owner review: compare the housing through both covers at grazing angles, headlights off/on, rain and distance transitions. Check the gold section, repainting and wheel blur. No gameplay validation or installation.

Future fleet selection: FH1, FM4, FM3, FM2 in descending preference. Resolve identity across games by manufacturer, model, generation, year and trim with explicit aliases and a conflict report before assigning IDs. Preserve genuinely distinct race variants. Review Porsche and Abarth 500 collisions before any full build. This pilot does not change the registry.
