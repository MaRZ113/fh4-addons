# fixes18: wheels

On top of `FIXES18_OPTICS_GAUGES.md`, as a separate change. Offline measurements only.

## Blur UV0

`wheel_blur` and `wheel_blurlip` sample one flat runtime picture of the wheel through UV0. The converter left the source
atlas coordinates there. `normalise` now writes `U = 0.5 - s * Z`, `V = 0.5 - s * Y` about the spindle for the blur
materials only, chrome included, with one scale for every LOD. 61 stock wheels use this form (s 3.0 to 3.6, mode
0.5 / 0.14). A source scale is taken only within 5 % of that mode. `EXPANDED_GARAGE_WHEEL_BLUR_UV=source` restores the old
coordinates. UV2, positions, tangents and static parts stay.

## Wheel AO fallback

Wheels without an AO map take the geometric profile (`fh4_running_ao`) whatever `EXTERIOR_AO` says. Empty or constant UV2
counts as missing; existing maps and valid UV2 are kept. `EXPANDED_GARAGE_RUNNING_AO=off` disables it, `=smooth` is the
old rule.

## Rim logo layer

On coloured rims the logo mask took the paint itself for a logo and covered the rim solid, AO and player paint included
(SUB_ImprezaTommyKairaM20b_98: alpha 1 everywhere). If the plain mask covers more than 60 % of the rim's surface, it is
rebuilt against the rim's own paint, taken by 3D area. Other rims keep the plain mask unchanged (35 of 480 differ).
`EXPANDED_GARAGE_RIM_LOGO_BASE=off` restores the old mask.
