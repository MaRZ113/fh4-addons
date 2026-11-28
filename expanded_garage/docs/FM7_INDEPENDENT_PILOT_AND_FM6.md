# Independent FM7 pilot and FM6 format comparison

## FM7 pilot

The first run used the converter as it stood after `fm7-pilot-08-962c`. It stopped at the Renault R.S.17's multi-cloud `PhysicsDefinition.bin`. A second unmodified run excluding the Renault converted both Porsche archives, then stopped at the Lincoln manufacturer record. The subsequent Lincoln scene probe exposed a separate parent-ID issue. The production changes are restricted to the FM7 path.

| Car | FH4 ID | Meshes | Vertex stream pairs | Source → target light emitters | Granny files | Cockpit image references | Scene upgrades |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Renault R.S.17 | 2845 | 987 | 1,527 | 0 → 0 | 10 | 7 | 0 |
| Porsche #1 919 Hybrid 2017 | 2774 | 1,411 | 2,322 | 80 → 80 | 7 | 12 | 0 |
| Porsche #78 935/78 | 2548 | 1,776 | 2,940 | 9 → 9 | 12 | 6 | 0 |
| Lincoln Continental 2017 | 2857 | 2,185 | 3,371 | 266 → 268 | 15 | 17 | 6 |
| Nissan Juke Nismo RS | 2136 | 2,159 | 3,485 | 50 → 46 | 18 | 1 | 6 |

### Geometry and materials

The Civic control validated 2,167 meshes. The five pilot archives validated another 8,518 meshes and 13,645 stream pairs, including packed positions, normals and UVs. The importer checked draw ranges, LODs, material slots, UV and position transforms, index buffers, skin, morph and skeleton data. The audit reopened the output ZIPs, checked CRCs and mount offsets, and resolved Modelbin, Materialbin and Swatchbin paths against the staged archives and native FH4 libraries. All five reported zero unresolved dependencies and no generated missing-layer material fallback. Appearance under FH4 shaders remains a runtime check.

### Lighting, animation and instruments

The audit checked the source attachment list, emitter transforms including damage transforms, preset indices and target projector paths. The two additional Lincoln emitters complete native projection pairs. The Juke loses four auxiliary amber flares under the existing turn-section conversion. The R.S.17 has no emitters in its source `Lights.bin`.

All 62 Granny files and all five cockpit XAML layouts match their FM7 source bytes. The 43 local cockpit image references resolve to packaged Swatchbins. The Juke retains its speedometer and tachometer animations, and the 935/78 retains its tachometer animation. The ForzaVista pass added 94 icon bindings across the five cars with zero unresolved icon aliases. The runtime behavior of lamps, needles, digital telemetry, and ForzaVista pins remains open.

### Physics and tuning

- The R.S.17's v14 collision file contains a 61-point chassis hull followed by two 36-point volumes concentrated around the front and rear axles. The importer validates all three records and uses the main hull for FH4's v27 two-shape chassis profile. The two axle-area source volumes are reported as unmapped. Their contact and damage behavior needs separate evidence before assigning them to FH4 shape roles.
- Missing makes are now registered by manufacturer code and a matched country key, with English localization and both source logos encoded into the mounted Horizon presentation archives. The Lincoln is the first such case. Existing manufacturer rows remain intact.
- A positive Carbin upgrade parent names a `Data_CarBody.Id`. The upgrade itself has its own table and ID space. The importer remaps them separately. The independent readback checked body ownership and stock flags for the Lincoln and Juke.
- Stock body, engine, driveline, spring/damper, brake and tire records were counted against FM7. Sampled core physical fields matched. Two Lincoln engine swaps and three Juke engine swaps were omitted because their same-ID FH4 rows differ from FM7. The supplied FM7 GameDB has no `List_UpgradeMotor` row for the 2017 919, so the import does not establish a separately modeled electric assistance system. Handling, class behavior, and the tuning menus have yet to be tested in game. The [follow-up](FM7_PILOT_FOLLOW_UP.md) identifies the exact swaps, compares the 919 powertrain records and documents the closest native FH4 collision profile.

### Audio

| Car | FH4 event | Imported RPM loops, engine / exhaust / intake |
| --- | --- | --- |
| R.S.17 | `GMC_Syclone_92` | 15 / 5 / 6 |
| 919 Hybrid 2017 | `MIN_CooperS_65` | 12 / 11 / 14 |
| 935/78 | `POR_911Turbo_82` | 14 / 28 / 15 |
| Continental | `NIS_GTR_12` | 13 / 9 / 12 |
| Juke Nismo RS | `REN_ClioRS_13` | Native FH4 event also referenced by FM7 |

The 919 is mapped in FM7 to the 2015 919 bank. It carries donor recordings labeled as Cayenne engine, S14PG exhaust and GT350R intake. The shared importer now recognizes full role names followed by `_Acc`, allowing all three groups to be compiled. The original FMOD mix and auxiliary effects are not reproduced by these loops. The pilot uses native FH4 event and mixer metadata, with source-derived off-throttle approximations. Playback, especially the event transitions on the 919 and R.S.17, remains a runtime check.

Readback of the installed sound archives verified 20 packs, 490 loop entries and 40 sweeps. The loop check decoded mono 48 kHz MS ADPCM, validated RPM ordering and cycle counts, and measured headroom and adjacent on-throttle levels.

### Regression and installation

All five earlier FM7 car archives rebuilt byte for byte against their original FH4 baseline. Their selected source audio tracks matched, and all five 962C packs matched the deployed level-balanced packs. The test suite passed 108 tests with the long legacy rig compilation case excluded from that run.

The 40-file `fm7-independent-pilot-10` overlay was installed over `fm7-pilot-08-962c` with the game closed. Installed hashes and rollback preimages were verified, and earlier car archives and adjusted 962C audio still match. `receipt.json`, `static-audit.json`, and `installed.json` are in `.scratch/fm7-to-fh4/independent-pilot-10`. No runtime compatibility was established for the new fleet.

## FM6 format comparison

The comparison used the supplied Xbox One mount at `G:/Forza_Folder/Forza Motorsport 6/FM6/Mount` and the FM7 PC install. The paired cars are `HON_CivicTypeR_97`, `NIS_Juke_14`, and `POR_19_919Hybrid_15`. REA identified the Civic ZIP, SHA-256 `cd8e9c2d5b1d63e19eeafe83fd977e3d282ec562084773ac5e2905cd57defdf1`. Its ZIP inventory provider cannot decode method 21, so the format-specific archive reader supplied member bytes for the comparison. No FM6 files were changed.

| Area | Observed in the sampled files | Reuse and adapter boundary |
| --- | --- | --- |
| Source discovery and archive | FM6 has one mounted `media` tree and `audio/fmod/durango`. FM7 PC splits `base` and `pcfamily`. Both use ZIP modes 0 and 21 for these cars. | Reuse the ZIP/LZX reader and the FH4 output packer. Add FM6 discovery for source paths, library precedence, audio, and thumbnail archives. |
| Carbin and Modelbin | All three FM6 scenes are version 5 and passed through the unchanged bridge to readable FH4 Carbin. The unchanged bridge and audits passed all 270 Modelbin, 5,562 Mesh records and 8,893 stream pairs. Three `TANGENT2` streams were dropped by the existing FH4 profile. | Reuse the bridge and geometry audits for the validated profiles. Check source upgrade references against the FM6 catalogue adapter. |
| Materials and shaders | Sampled wheel MatI blocks contain MTPR 2.0 in both releases. The FH4 index resolves all 196, 218 and 150 shared material/texture paths scanned in the three FM6 archives. | Reuse Grub/MTPR parsing, path resolution and native FH4 shader selection. Matching path strings establish availability, while matching parameter semantics and rendering require further tests. |
| Swatchbin and artwork | All 189 common Swatchbins sampled use FM6 TXCB 2.0 versus FM7 PC TXCB 0.0. None has identical texture payloads. The FM6 Civic livery mask has a 35-byte TXCH and fails the PC decoder. | Add a source texture decoder for the FM6 TXCH and verify the payload layout for each platform texture profile. Then reuse FH4 texture/thumbnail encoders. A header rewrite alone is unverified. |
| Skeleton, animation, instruments | All 71 FM6 GR2 files passed the existing signature, version 7, length and CRC checks. The Civic GSF passed too. Juke and 919 GSF use `29de6cc0baa4532b25f5b7a5f666e2ee` instead of `e59b495e6f631f141e13eba990beedc4`. Their v7 length and CRC still match. | Reuse verified container checks for compatible GR2 and graph records. Investigate the alternate GSF serialization and instrument binding before adding a graph adapter. |
| Lights | FM6 uses the same parsed v2 framing and a 39-name preset library. The unchanged converter produced FH4 v1 output for Juke (50 emitters) and 919 (38). The Civic has two `depricated` records absent from the library. | Reuse v2 parsing, FH4 emission assembly and the named preset resolver. Add a source policy for unregistered presets based on their source flags and role. |
| Collision | FM6 uses v13. The three point-cloud payloads are byte-identical to the corresponding FM7 v14 payloads at offset 196. FM6 ends in eight zero bytes and FM7 ends in twelve. | Add a v13 reader with its own envelope/trailer checks. Reuse the existing FH4 v27 builder. |
| Catalogue and strings | The existing decryptor recovered FM6 SQLite. It has 228 tables against FM7's 226, with 205 shared. Core car, engine and drivetrain columns matched. FM7's tire table adds seven columns. FM6 English car and manufacturer strings use the existing legacy string framing. Unchanged catalogue import reaches `CameraOverrides` and requires three missing `CamNoWheelCockpitOffset` fields. | Reuse graph collection, localization decoding, key remapping and insert-only compilation. Add an FM6 normalization pass for schema gaps with native evidence for defaults. Recheck enums and relation tables per subsystem. |
| Audio | The three banks are FEV/FSB5 in both releases. FM6 banks use codec 10, identified as Xbox Media Audio 2 by vgmstream. FM7 PC uses codec 16. The Juke's FM6 donor event is `NIS_IDxNISMO_15`, while FM7 uses `REN_ClioRS_13`. | Add FM6 bank dispatch and source-track selection. Reuse the granular FH4 pack builder after decoded loop timing and names are verified. Keep FM6 event mapping separate. |

An FM6 adapter should normalize source differences before passing records to the current FH4 build and audit stages. The FM6 checks establish structural reuse for the sampled records. A full FM6 conversion and game run remain open.
