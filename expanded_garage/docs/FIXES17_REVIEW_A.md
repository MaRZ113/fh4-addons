# fixes17: owner review A of fixes16-01

Input: the owner's in-game test of package fixes16-01 (25 cars checked, 12 defects). This phase fixes the
converter, not individual archives; every change has a switch for bisection.

## P0: geometry and collision blown up by the lamp layer separation

fixes16 separated crossing translucent lamp layers after the 2 mm glass lift by pushing vertices over the
unbounded plane of a neighbouring face, pair after pair, without a limit or a result check. Shared vertices were
pushed again and again and the outcome depended on the draw order. Saab 99 Turbo (12374): glassLHL reached
Y -4015 m / Z +3243 m, and through the render bounds and the convex envelope the collision hull spanned
X -353..174 m. Forza NSX (12505): the amber lens rose 35 mm out of its section.

Fixes:

- `fh4.lift_lamp_glass`: the plain lift is the default again (`EXPANDED_GARAGE_LAMP_LAYER_SEPARATE=bounded`
  enables the new local solver). Vertices that two translucent layers of one LOD share (to 10 um) move along the
  mean of their normals, so a seam stays joined (`EXPANDED_GARAGE_LAMP_SEAM_LIFT=off`). Fresh crossings after the
  lift: NSX tail 270 -> 7, GT3 RS 7 -> 2, Cayman R 9 -> 0; crossings with opaque reflectors unchanged. GT2's 39
  are not seams and remain (see optics below).
- `fh4.separate_lamp_layers` (opt-in): only crossing pairs i[k], j[k], each against its own partner
  (`fh4_lamp_layers.paired_crossings`); corners that project inside the inner face; corrections from one
  snapshot per pass, aggregated once per welded vertex along the duplicates' mean normal; at most
  `LAMP_LAYER_EXTRA_M` (0.5 mm) beyond the plain lift; independent of the draw order; the plain lift returns
  when crossings grow.
- `fh4_geometry_guard`: every lifted island is checked against the plain lift (finite, displacement, flipped
  faces, stretched edges) and reverted whole on a fault.
- The collision hull is built from the authored exterior frozen before any cosmetic move (`physics_exterior` in
  `make_models`), not from the final render geometry.
- Before the bounds and collision are written, every exterior and cockpit vertex (all LODs) must lie within
  0.5 m of the authored stock body and the collision within 5 cm of it; otherwise the build fails. Coordinates
  are never clipped.
- `fh4_archive_guard` reads a packed archive back (every Mesh of every scene modelbin, both sides, all LODs,
  through its quantisation, plus physicsdefinition.bin) and checks it against the car's LOD0 core (the union of
  every car-frame mesh's 5th-95th percentile box) with a 0.75 m margin: `python -m expanded_garage.fh4_archive_guard
  <zip|dir>`. Census of the 488 installed cars before this phase: one fault, the Saab (4015 m); the largest
  legitimate overhangs are 0.55-0.59 m (SC430 GT, BMW M1 roof parts). All 32 rebuilt cars pass.

## Gauges

- `fh4_motion.matched_rotation`: needles whose poses share topology but not vertex order (Corvette GS 12158
  speed/tach, 41.5 mm index-wise miss) are matched point to point: deduplicated points, principal-axis starts
  with every det +1 sign choice, one-to-one assignment and Kabsch, symmetric largest nearest-point error
  (`EXPANDED_GARAGE_NEEDLE_MATCH=off`). Corvette speed/tach/fuel: 0.010/0.012/0.011 mm.
- When the mid pose sits more than 15 % off the middle of the sweep (Corvette speed 0.706; fleet 0.42-0.61) the
  needle angle runs linearly in the input fraction instead of through the mid pose
  (`EXPANDED_GARAGE_NEEDLE_MID=pose|linear|auto`); build.json records `mid_fraction` and `sweep_interpolation`.
- Diagnostics for the Cobalt SS (12155): `EXPANDED_GARAGE_GAUGE_HOLD` holds named needles at fixed angles,
  `EXPANDED_GARAGE_GAUGE_SWAP` trades two needles' input channels while they keep their bones and pivots.

## Glass, decals, body

- `fh4_model.uv_stretch` / `principal_detail`: a pane UV1 whose area-weighted median anisotropy exceeds 3
  (TT '07 glassF 6.6-7.5, glassR 12-15) is replaced by the pane's principal projection at
  `GLASS_DETAIL_DENSITY` with a car-stable axis orientation (`EXPANDED_GARAGE_GLASS_UV1=stretched`). Lamp
  lenses and TEXCOORD2/3 are untouched.
- `fh4.cabin_badge_split`: a cabin decal also repeats an exterior decal when an exterior sample lies on its
  normal line within 8 mm deep and 1.5 mm aside (HPD Fit a_pillar badge 1.3-7.3 mm under the livery badge)
  (`EXPANDED_GARAGE_CABIN_DECAL_DEPTH=off`).
- Diagnostic `EXPANDED_GARAGE_STRIPE_BORDER=stripe`: white fixed texels within 6/2048 of the stripe fill join
  the stripe layer (Corvette GS keyline).

## Plates and exhaust

- `fh4_plate.lamp_seat`: the donor plate lamp moves along Z onto the panel above the plate when its housing top
  stands off it consistently (TT '04: 25-29 mm). Opt-in (`EXPANDED_GARAGE_PLATE_LAMP_SEAT=on`): the same
  measure finds 5-45 mm on ten other cars the owner did not report, so it ships as a TT '04 trial variant. Diagnostic
  `EXPANDED_GARAGE_PLATE_DROP_M`.
- Exhaust locators bound to the rear bumper upgrade as native cars bind them (33 FH4 cars, e.g. ALF_155_92:
  PartType RearBumper, the row's Id and level, the stock row as parent): when the race rear bumper carries its
  own tail pipes (M20b), the stock tips belong to the stock bumper and the race outlets to the race bumper (one
  outlet per pipe: its skins within 5 cm across the car are merged)
  (`EXPANDED_GARAGE_RACE_EXHAUST_LOCATORS=off`).

## Optics

- Diagnostic `EXPANDED_GARAGE_FH1_SIDE_MARKER_FUNCTION=70`: the FH1 `taillightst` rear side marker unlit.
- GT2 / Cayman R lens order is probed per car with `EXPANDED_GARAGE_LAMP_GLASS_MODEL=joined`; it stays off by
  default (BMW M3 GTR sides lit unlike).
