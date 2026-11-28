# FM7 pilot follow-up and FH4 feature assessment

This is a read-only investigation of the installed `fm7-independent-pilot-10` overlay, FM7 PC, FM6 Xbox One and the supplied tools. No game files, converter behavior or saves were changed. No game session was run.

## Renault R.S.17 collision

The original `PhysicsDefinition.bin` (SHA-256 `a26b12dad5bf3dcff3d8720ed6c16e8417be5b523d527b38492eccfcc920cfc7`) has three chassis-space type-5 point clouds, all flagged `0xF05`. It has no child physics definitions and its 12-byte assignment tail is zero. Coordinates use X for lateral, Y for vertical and Z for longitudinal position.

| Cloud | Points | X range, m | Y range, m | Z range, m |
| --- | ---: | ---: | ---: | ---: |
| Chassis | 61 | −0.904…0.899 | −0.032…1.072 | −2.482…2.982 |
| Front | 36 | −1.000…1.000 | −0.069…0.580 | 1.460…2.119 |
| Rear | 36 | −1.000…1.000 | −0.069…0.580 | −2.120…−1.461 |

The front cloud is centered at Y=0.256 m and Z=1.790 m. The front spindle centers are at Y=0.256 m and Z=1.787 m. Both rear spindle centers also fall inside their cloud. Each cloud spans both left and right wheel areas, has zero vertices within 0.1 m of the centerline, and extends about 0.10 m farther laterally than the chassis. The same structure occurs on FM7 `REN_2_FormulaE_15` and FM6 `LOT_8_E23_15`. This is strong evidence for auxiliary envelopes around open-wheel axles. The exact contact filter or call sites that consume them remain unknown. They are serialized chassis shapes with paired axle geometry.

The native FH4 `NAP_Railton_33` is a useful target control. Its v29 array has five `0xF05` clouds: three geometrically distinct clouds for chassis and two axle areas, followed by two full-size envelopes, one with a 0.2 m floor. Its point margin is `0.0001` and its trailer words are `(0, 0, 0, 1, 0xFFFFFFFF)`. The current R.S.17 v27 target has two chassis-wide shapes with flags `0xE05` and `0xB05` and a zero trailer. The FH4 archive census found multiple four-shape profiles as well, but sampled examples use full-length alternate body shapes and nonzero assignment data.

**Disposition:** keep the two axle clouds for a separate open-wheel collision candidate. Railton demonstrates a native format for preserving their spatial separation. Test a v29 candidate against the current v27 baseline in FH4 at wheel-height barriers and side contacts, then check kerbs, bottoming and visual damage. Keep wheel physics and tyres identical across the comparison. A simple union in v27 would enlarge the chassis across the tire area and lose the separate shape roles. No production collision change is justified by the static comparison alone.

## Porsche 919 Hybrid

- The only supplied FM7 `GameDB.slt` has no `List_UpgradeMotor` record for the 2017 #1 (2774) or 2015 #19 (2554), and no 919 row in `Data_Motor`. The table is populated for the Formula E control. Native FH4 i8 and 918 rows likewise show how hybrid-branded vehicles can use this catalogue convention without a separately linked motor.
- Both FM7 919s use one stock engine and an identical full-throttle torque curve (IDs `2905000` and `2683000`, with equal contents apart from the key). The 2017 curve is preserved in FH4, as are `GameTorqueScale=0.7`, the 9000 RPM redline, the transmission and the AWD differential. `PowertrainID=5` maps to drivetrain 3, mid-engine placement 2 and AWD icons. The row has no battery or boost state.
- `EngineGraphingMaxPower=671.13` is close to the real car's advertised system output of about 662 kW and well above its approximately 368 kW combustion engine. Together with the fixed AWD catalogue this is consistent with approximating combined output in one powertrain. The compared data establishes no separate front MGU, battery state, regeneration or conditional electric boost in the port. It does not establish the absence of additional behavior inside the original FM7 executable. The cockpit boost artwork is not evidence of a separate simulation. [Porsche 2017 powertrain description](https://newsroom.porsche.com/en/motorsports/porsche-world-premiere-monza-919-hybrid-2017-le-mans-prototype-13583.html)

## FMOD events and swap eligibility

The FM7 event name comes from FM7's `CarEngineEventMapping.xml`, with the car name as the implicit event name. The importer either binds the corresponding native FH4 event when it already exists, or uses an FH4 event with native metadata and replaces its granular sample packs. It does not copy FM7 Studio event families or their original auxiliary effects. Sharing an event name or FSB5 codec does not establish event-level compatibility. For example, both Clio banks use FSB5 codec 16, but the FM7 bank has 175 named subsounds and the FH4 `PG` bank has one subsound. The FH4 event still comes from FH4.

| Car | FM7 event | Installed FH4 event and source |
| --- | --- | --- |
| Renault R.S.17 | `REN_RS17_17` | `GMC_Syclone_92` plus 15/5/6 FM7 engine/exhaust/intake recordings |
| 919 2017 | `POR_19_919Hybrid_15` | `MIN_CooperS_65` plus 12/11/14 recordings selected from the source bank, whose groups are labeled Cayenne, S14PG and GT350R |
| 935/78 | `POR_78_935_78` | `POR_911Turbo_82` plus 14/28/15 FM7 recordings |
| Lincoln Continental | `LIN_Continental_17` | `NIS_GTR_12` plus 13/9/12 FM7 recordings |
| Juke Nismo RS | `REN_ClioRS_13` | Native `REN_ClioRS_13` lookup and bank, the same event identity FM7 assigns |

The 919's FH4 donor is a coarse event/mixer fit. Selecting source recordings does not restore original event curves, turbo, shifts, transmission, limiter, or any hybrid audio behavior. A closer mixer donor is a separate comparison from audio-sample transfer.

All five omitted engine swaps have a row with the same engine ID and `MediaName` in FH4. The current importer accepts an existing non-stock parent only when the whole row compares equal across the databases. The rejection is therefore a conservative importer limitation, not an unavailable engine.

| Vehicle | Candidate | Engine ID | Fields that differ |
| --- | --- | ---: | --- |
| Continental | `CHE_SS_14` | 2262 | inertia, fuel burn, graphing torque and power |
| Continental | `LAM_GallardoLP570_11` | 782 | inertia, fuel burn |
| Juke | `NIS_SkylineGTRVSpecII_02` | 199 | inertia, fuel burn |
| Juke | `NIS_370Z_10` | 551 | inertia, fuel burn |
| Juke | `MAZ_55_787B_91` | 795 | fuel burn |

The Lincoln's drivetrain swap 2170 and both Juke drivetrain swaps 2170 and 2102 match and were admitted. A future swap mode can bind existing FH4 engines by validated identity and preserve the original menu choices with FH4 physics and the native upgrade graph. A source-fidelity mode requires the complete FM7 engine subgraph under a new ID, including camshaft/curve and upgrade relations. Keep these two semantics explicit and never overwrite native rows. The five swaps remain omitted in the installed pilot.

## Local references for the FM5/FM6 source adapters

- `tools/fm5-car-importer-1.0.2`: its FM5 → FH2 workflow separates DB graph collection, missing target data, audio and lamp donors, resource repack and reversible deployment. `Fm5ModelConverter.cs` resolves shader inputs per material and rewrites VLay/VerB and mesh stride/offsets without moving positions or indices. Its FH2 semantics are useful test cases for Expanded Garage's existing target-shader-driven code. The shipped workflow borrows sound and lights, and documents dirt, name and thumbnail limitations. Its release identifies the supported FH2/Azimuth versions. No scripts were run.
- The ZephyrSkies FM6 Formula E, Modern Formula Racing and Modern Le Mans packs carry format-2 database deltas, string overlays and assets. A common dependency owns shared rows and resources. In paired FM6 original/pack comparisons for the E23, Formula E and 919, `PhysicsDefinition.bin` is byte-identical v13 (three shapes for each open-wheel car, one for 919), and the alternate-signed GSF is byte-identical. Carbin and wheel Modelbin change. Lights change from source v2 to the FH2 pack's v1. Across 105 common texture members, 84 keep exact TXCB payloads, 21 differ, and all retain TXCB 2.0 in their older FH2 Grub 1.0 envelope. This is a useful test oracle for FH2, not evidence that the Xbox texture payload is directly usable in FH4 PC.
- The FM5 Vintage Le Mans pack uses the same data-delta packaging approach. The FH2 Extra Options mod documentation separates common database rows, assets and string deltas and describes deconflicting overlays. The FH4 importer can use these pack manifests as comparison inputs while keeping its native archive, locale and insert-only database stages.
- The FM6 packs contain 107 banks under `audio/fmodanthem/durango`. After stripping `PG_`, 85 have a same-name source bank in the mounted FM6 sound tree. All 85 differ at the container level. 84 keep byte-identical codec-10/XMA2 audio data blocks; one changes codec 10 to 2 with different sample data. The 919 retains 87 subsounds and the exact 2,037,760-byte sound data block, while FSB5 header and names extents change. This demonstrates that adapting the bank can preserve original compressed samples. It does not establish that the rewritten FH2 event metadata or XMA2 payload will load in FH4 PC. Use the pair to identify container, event and sample changes separately.
- `FH6LocalModTool_v1.3.0`: the release notes describe an asset workspace with DB browsing, ZIP method-21 handling, encryption and animation helpers. The included ACL tools are leads for newer animation profiles. REA evidence `ev_7aed20df6794c2dc92e8a046fc86265313b80ae5b489544f2a6706e379a0d920` records a PE32+ host without a CLI data directory, so direct managed-source inspection did not expose the implementation. The supplied notes do not establish an FM6 Xbox Swatchbin or FH4 GSF decoder. Reuse the local LZX reader already validated in Expanded Garage.

## FH4 feature assessment

These are independent optional features for the offline FH4 test host. No FH2/FH3 offsets or third-party runtime patches were installed.

| Feature | Evidence in FH4 and useful reference | Implementation boundary |
| --- | --- | --- |
| Roof toggle in free roam | Native `FER_Portofino_18.zip` contains `roof_open.gr2`, `roof_close.gr2`, the roof model, and a `roof_StateMachine` string in GSF. FH2 Extra Options demonstrates event detection, stationary local-car input, animation detail changes, and cancel/restore on context changes. | First verify the FH4 dispatch and animation-detail path on Portofino. Enable only for graphs that expose a valid event pair and a known state or toggle event. Test parked, moving, focus loss, car change and photo entry. Asset inventory alone does not establish native dispatch in free roam. |
| Headlights, hazards and turn signals | FH2 Extra Options keeps manual headlamp state across native resets and distinguishes gameplay input from menus. FH4's imported headlamp projector and turn-material functions are already present on supported cars. | Find a per-local-car manual override for the headlight state and verify both emitters and material state. For hazards/indicators, use independent left/right state and audit authored lamps per car. A universal key binding is feasible. Visible turn signals on every car require a coverage pass and cannot be promised for cars such as R.S.17 with zero source emitters. |
| All Stock Rims category | The staged FH4 catalogue contains 802 distinct stock rim IDs referenced by drivable cars. `WheelCategories` has four rows and the expected stock flag, names and icons. Extra Options projects stock IDs into a virtual list and routes borrowed rims through the donor car archive, including mod cars. Portofino and Juke each bind a single authored stock wheel mesh, while 919 binds separate LF/LR models. | Start with a read-only wheel-ID/asset inventory and resolve all four corner placements with the native cloning/mirroring rules. Prototype the preview and equipped/restore flow with the current stock selection preserved. Simply adding `WheelAnnotations` cannot establish that the replacement loader can find donor geometry or AO. |
| Unrestricted Photo Mode | The supplied AIO source has an FH4-specific `PhotomodeCheats.cs` with separate collision, height, zoom and movement paths. FH2 Extra Options independently documents the separation between world and showroom restrictions. The mounted FH4 `Camera.zip` decrypted read-only. `CameraSettings.ini` exposes radius 100, ceiling/floor 30 and max height 4; `ShowroomPhotomode.ini` has its own collision values. | Prioritize a reversible FH4 world-camera parameter trial, verify the actual limits and retain the showroom's native camera. Full free camera needs independent confirmation of the collision and secondary height/bounds paths on the installed FH4 build. The AIO source is a feature map, and its older patch addresses and ancillary integrations are outside this trial. |

The closest first candidates are Photo Mode limits and the stock-rim inventory because there are direct FH4 assets and schema to verify. Roof and lamp control depend on resolving FH4's live per-vehicle state and input lifetime. Keep any later changes outside the FM7 conversion path so the importer and existing game payloads can be regression-tested independently.
