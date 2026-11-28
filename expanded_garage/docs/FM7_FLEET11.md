# FM7 fleet 11

## Engine swaps

The FM7 importer accepts a same-ID target engine when the native media name, engine layout, cylinder class, induction, rotation and fuel flags agree and the target has exactly one populated stock camshaft torque curve. It preserves the FM7 swap row and uses the native FH4 engine and tuning graph. The existing drivetrain equivalence rule is unchanged. Rejections remain in the receipt. Reused native engine IDs are never written. The five requested cases are Continental engines 2262 and 782 and Juke engines 199, 551 and 795.

## Audio

The existing native event fast path retains the exact compatible FH4 event identity. For source recordings, the selector checks that the event bank exists and ranks fuel/rotary type, cylinder class, aspiration, configuration, car type, placement, power and manufacturer. The native granular binding comes from that same donor when possible. Otherwise the same ranking independently selects a donor with a verified granular bank. The receipt lists both references. The source recordings, level matching and target granular pack format stay the same. This does not compile FM7 event metadata or create new hybrid dynamics for the 919.

## Experimental R.S.17 collision

`import-fm7 --open-wheel-v29` enables a separate profile for an FM7 point-cloud record with one chassis and compact clouds on opposite sides of the longitudinal origin. Single-cloud cars retain v27. The experimental profile copies the three source XYZ arrays in order, writes the stock Railton point margin and adds full-size envelopes with floors at zero and 0.2 m. It writes the observed five-cloud v29 roles and trailer. The full-size envelope is generated from all three source point sets. Its contact and damage semantics require a game test.

The v29 overlay is separate from GameDB and the audio mapping. Rolling back that overlay restores the v27 car archive and mount while retaining the swaps and event selection.

## Static readback and deployment

- All ten FM7 cars rebuilt with zero unresolved asset references. Nine vehicle archives match their installed predecessors byte for byte. On the tenth, R.S.17, only `PhysicsDefinition.bin` differs inside the ZIP. The default v27 build reproduced the former R.S.17 archive byte for byte.
- SQLite comparison against the previous installed fleet found 15 new `List_UpgradeEngine` rows and no other logical row changes. This includes all five requested swaps and ten matches on the earlier Legacy, IDx, 904 and Odyssey. The 919 still has zero motor swap rows.
- The 919 now uses `HON_CivicGRC_16` with the Focus RSRX granular configuration. The R.S.17 retains the Syclone event with a turbo inline-six granular configuration. These are target profiles for the imported recordings. The fallback profile for the 935 and 962C is a Trophy Truck granular binding, so its ancillary mix deserves particular runtime scrutiny. The 962C samples match the installed level-balanced packs byte for byte. The 904's five packs now use the shared level-matching step too. The audit reopened 30 installed sound packs, verified bank availability and checked that every original source-track list matched its previous receipt.
- FM2 M20b and FM3 Cayman S were extracted from local source and rebuilt against their own preserved pre-addition FH4 snapshots. Their integrated archive, SQLite and mount checks passed. The FM2 package stages seven files and the FM3 package stages twelve, both offline installable. These regression builds were staged separately from the deployed FM7 overlays.
- FM4 source extraction was rerun successfully for Suzuki SX4, Honda Integra and July DLC RUF CTR2. The complete 109-test run with default AO passed, including native wheel, instrument and model assembly for all three controls. The run with per-part and cabin AO baking disabled passed all 110 tests, including the swap test added after the default run started. The 19-test FM7 run also passed separately.
- Installed `fm7-fleet11-main` (seven files) and `fm7-fleet11-open-wheel-v29` (two files). Verified output hashes and rollback preimages. A rollback/reapply test verified v27 restoration while the main seven files remained installed. All 65 files across both cohorts and their updates match their expected hashes after reapply.

```powershell
python -B -m expanded_garage overlay-rollback --host game/ForzaHorizon4 --name fm7-fleet11-open-wheel-v29
```

This restores the v27 experiment baseline. Roll back `fm7-fleet11-main` afterwards to restore the previous engine and audio configuration as well.

## Required checks in FH4

- **R.S.17:** compare v27 and v29 using the same tyres, speeds and setup. Check front/rear wheel-height side contacts, narrow barriers, kerbs, bottoming and damage. Reload the car and return to free roam before repeating with the other overlay.
- **Continental and Juke:** confirm the available engine and drivetrain choices, preview and install each restored engine, browse its parts, switch back to stock, then reload and verify saved selection, PI, torque, gears and sound.
- **Audio:** drive all ten cars. In each updated event check idle, slow RPM ramp, shift, coast, limiter, and cockpit/exterior transitions. Check the 962C's former level jumps and confirm the 919 has no new battery/boost behavior.
- **Visual and legacy controls:** spot-check lights in at least forward/reverse/braking states, ForzaVista, digital and analogue gauges and one supported visual upgrade. Repeat menu and driving smoke tests on M20b, Cayman S and the retained FM4 controls.

[FM6 source profile](FM6_SOURCE_PROFILE.md) · [Independent optional FH4 modules](FH4_OPTIONAL_MODULES_PLAN.md)
