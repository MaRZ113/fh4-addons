# fixes18: lamp optics, turn signals, gauges

Base: 73788b7 (fixes17). Offline measurements only; nothing here is confirmed in game until the owner tests it.
Wheels are a separate change (branch `codex/fleet-wheels-18`).

## Lens lift

`lift_lamp_glass` raised lens vertices 2 mm along their own normals, so coincident vertices of one ribbed lens parted
(HON_IntegraR_00: 328 of 481 rays still met the red lens). Coincident positions now move together, also inside one
draw. When a seam would open by more than 0.1 mm, or the lift makes layers cross that the source keeps apart, the whole
lamp moves by one common offset (0 to 2 mm, the smallest that clears its surroundings).
`EXPANDED_GARAGE_LAMP_LIFT_MODE=plain` restores the old lift.

## Cover copies of housing lenses

`uncovered_lamp_glass(lens_cover=True)` removed a whole island when 20 % of it lay on the housing lens. It now removes it
whole only if the housing covers 95 % of its surface straight on and at 20 degrees to four sides; otherwise only the
covered triangles go. `EXPANDED_GARAGE_COINCIDENT_LENS_COVERAGE=off` restores the old rule.

## Turn signals

A signal is data on the draw (`fh4_model.Signal`: side, function, origin, rest label/material) instead of a relabelled
material. A signal found in the source is bound as before. One inferred from an amber lens over a reflector is only reported
(`motion.turn_signals`, `bound: false`) and keeps its source reflector: binding it replaced the resting look with the
donor lamp on 169 cars. `EXPANDED_GARAGE_TURN_INFERRED=strict` binds them on a textured base; the lit state is untested.

## Body lamp sections

Amber lenses in `body` crossed the reflector behind them. They are parted along the lamp's own axis in 0.25 mm steps up
to 1 mm, judged on vertices rounded as the packed body rounds them, and only if no neighbour is crossed anew.
`EXPANDED_GARAGE_BODY_LAMP_LAYERS=off` disables it.

## Needles

The FM3 Cayman fit runs first, then the shared solver, then a partial match for poses that lost vertices. It rejects
ambiguous directions, poorly spread support and poses that do not share one axis. Needles left on the root bone are listed
with the reason in `motion.unbound_needles`. `EXPANDED_GARAGE_NEEDLE_PARTIAL=off` disables the partial match.

## Diagnostic switches (off by default)

| Switch | Effect |
| --- | --- |
| `EXPANDED_GARAGE_GAUGE_BAKE=speed:90,boost:120` | needle angle in the mesh, marker cube on the tip, static clip |
| `EXPANDED_GARAGE_GAUGE_GRAPH=popup` | the popup gauge graph in place of the boost one |
| `EXPANDED_GARAGE_GAUGE_INPUT_SWAP=speed,tach` | swaps two graph inputs; clips, tracks and bones stay (boost has a signed range the speed node cannot hold) |
| `EXPANDED_GARAGE_BODY_LENS_MODEL=joined` / `uncovered` | body lens drawn in the cover's model / cover glass off |
| `EXPANDED_GARAGE_DIAG_FRAME=quadrants` | window frame in four colours, different ones for the cabin copy |
