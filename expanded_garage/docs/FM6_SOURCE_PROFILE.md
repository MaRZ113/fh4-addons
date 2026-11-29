# Forza Motorsport 6 source profile

`import-fm6` uses the shared FH4 vehicle compiler with an FM6 Xbox source profile. Specify the FM6 installation directory containing `Mount/media`, or the mounted directory containing `media`. The local ForzaTech Studio build needs its Xbox XG detiling library available to the headless bridge. XMA2 decoding uses vgmstream. The mounted source and its GameDB must include any requested DLC.

```powershell
$source = 'G:/Forza_Folder/Forza Motorsport 6/FM6'
$hostPath = 'game/ForzaHorizon4'
$out = '.scratch/fm7-to-fh4/fm6-pilot-new'
python -m expanded_garage import-fm6 --fm6-root $source --fh4-root $hostPath --out $out --open-wheel-v29
python -m expanded_garage verify-fm6 $out --fh4-root $hostPath
```

The optional host check verifies preimages before installation. After installation, omit it to verify the staged files independently. Repeat `--car` to select source media names. A separate baseline is required to test an FM6 car with an occupied FH4 media name. The packaged FM6 control contains Juke and Lotus and was built for an isolated baseline. The live FM7 Juke kept its original ordinal and archive.

## Source and format comparison

- Civic Type R '97 is common to FM6 and native FH4. The pre-conversion control measured Carbin v5 in both, then checked 2,145 meshes and 3,356 vertex streams through the shared bridge. Mesh 1.8 becomes 1.9. Index ranges, LOD fields, original supported vertex components, authored UV and position transforms, morph and skin buffers, and skeleton chunks are audited on each vehicle. FH4 shader inputs, weather colors/masks, selected light functions, mounted stock plates and Vista images use the shared target adaptations.
- The FM6 Juke control checked 2,123 meshes and 3,455 streams against its own original. The prior FM7 Juke has 2,159 meshes. The source comparison identified 179 common archive paths. The two releases are separate source variants.
- The FM6 Lotus E23 control checked 1,222 meshes and 1,971 streams. Its 23 Granny files and original physics definition are byte-identical to their ZephyrSkies Modern Formula Racing Pack equivalents. The FH2 addon uses a different lights payload and a different texture envelope. It is a comparator. The resulting FH4 Juke and E23 retain respectively 31 and 23 original animation files byte-for-byte. The Xbox little-endian 32-bit Granny v7 signature also occurs in native FH4. The importer validates the length and CRC before copying those graphs and rigs.
- Durango TXCB 2.0 uses a 35-byte TXCH. The bridge calls the Studio/XG detiler, then copies the actual mip rows at linear pitch using ceiling BC block counts and clamped dimensions. The earlier Studio DDS helper produced undersized tails for some rectangular chains. The FM6 adapter packs FH4 TXCB 0.0 using source GUID, compressed blocks, encoding, color profile, wrap/clamp domain, alpha flag and mip count. The current scope is full, single-slice, non-volume chains in the supported XG tile modes. Unclassified formats fail validation.
- PhysicsDefinition v13 uses type-5 clouds and an eight-byte trailer. Common passenger cars use the FH4 v27 shell; the optional Railton-derived v29 profile retains the original chassis and two axle clouds and adds two FH4 envelope clouds. Caparo's rear cloud extends about 2 mm beyond the chassis. A v13-only 10 mm containment tolerance admits millimetre-scale overhangs while continuing to reject unclassified large volumes. Caparo retains 36+36 axle points and E23 retains 74+74 with the trial flag. Dynamic behavior awaits an in-game test.
- The importer rebuilds the lights library in the FH4 layout using source attachment transforms and the shared projector/emissive adaptation. The v2 pair named `depricated` with front-headlight attachments and flags `0x10046` is recognized and reported when present. Unknown uses of that preset stop the conversion.
- GameDB insertion preserves existing rows and asserts SQLite integrity. Native IDs and source upgrade ownership are resolved before Carbin references are written. FM6's missing no-wheel camera offsets take the authored cockpit offsets. Its missing steering columns use the closest same-level/stock spring record from the native donor. The receipt lists destination-only fields, converted tire categories and omitted swaps. Celica has two verified native engine-swap mappings, and Aztek has two with one additional swap omitted.
- XMA2 FEV/FSB5 loop names carry a trailing GUID. The original names remain in the receipt; matching uses the prefix and measured RPM. The shared granular compiler decodes and resamples those tracks, balances neighbouring RPM samples and reuses FH4 event/mixer metadata. Off-throttle filters are an approximation. Celica uses source event `LOT_2Eleven_09`, as assigned by FM6. Tesla retains the original stock motor, power curve and motor upgrade records. The Tesla XMA2 bank contains `TES_Signature_Prototype_*` and `ElectircEngine_*` families with no qualified FH4 EV binding yet. The package declares its native Rimac EV event fallback.

## Pilot and validation

| Vehicle | FH4 ID | Meshes | Vertex streams | Light emitters | Animation files | Collision | Source loops E/X/I |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| Pontiac Aztek | 2138 | 1985 | 3175 | 31 | 31 | v27 | 13/22/13 |
| Toyota Celica SS-I | 295 | 2779 | 4259 | 57 | 23 | v27 | 14/29/20 |
| Tesla Model S P85D | 2101 | 1974 | 3179 | 214 | 28 | v27 | native EV fallback |
| Caparo T1 | 2129 | 1320 | 2054 | 44 | 23 | v29 trial | 16/29/11 |
| Lotus E23 | 2465 | 1222 | 1971 | 16 | 23 | v29 trial | 8/11/15 |

Caparo contains an unused base material `cap_symbols_003` with three absent local textures, also absent in the Zephyr package. The importer removed the orphan after verifying that no packaged model, Carbin or material uses it. Referenced materials keep the shared dependency validation. Chryslus Rocket 69 was not found in the mounted GameDB, car archives or supplied addon packs. It was separately distributed as FM6 DLC. A mounted original DLC archive, corresponding database and presentation data are needed to complete that pilot slot.

All 128 pilot GSF/GR2 members were independently compared byte-for-byte with the mounted originals. The control and pilot overlay receipts passed `verify-fm6` (21 and 40 files). Verification reopens archive CRCs and mount ranges, checks DDS-derived PC mip payload extents, validates animation CRCs, collision version/count and GameDB IDs, and verifies staged hashes, audio packs and supplied FH4 preimages. The full Expanded Garage suite passed 110 tests after placing its cache inside the workspace. The original cache location denied rename operations.

The local pilot was installed as `fm6-pilot-02` with 40 post-install hashes checked. Its journal and original shared files are under `game/ForzaHorizon4/.expanded-garage/overlay-fm6-pilot-02`. Back out overlays in reverse installation order with the closed game and the shared overlay rollback. This install is statically verified. In game, verify menu logos, all live LODs and tuning, Vista controls and instruments, day/night/braking/reverse lamp roles, granular RPM transitions and cabin perspective, Tesla acceleration and EV sound, and E23/Caparo curb and wall contact using a v27 comparison when needed.

## Showroom and road follow-up

The owner drove the Celica and Model S on `fm6-pilot-02`. Aztek and Caparo remained on the showroom spinner. The E23 crashed with access violation `0xc0000005` at `ForzaHorizon4.exe+0x38e65a0`. The 2026-11-29 10:29:43 local crash report records `load_ui_car` in Autoshow and `EmptySceneWithSpinner`, with a zero GPU HRESULT. The retained report has no dump. It identifies the failing phase and leaves the responsible asset unknown.

| Vehicle | Follow-up | In-game check |
| --- | --- | --- |
| Pontiac Aztek | Added the canonical front rim path from the one stock model bound at all four corners. Three local gauge/symbol materials now bind native FH4 shader families. Fitted an EU-size plate with two lamp emitters. Remapped four named amber turn sections. | Enter the showroom, change rims and bumper, drive with lights on. |
| Toyota Celica SS-I | Rebased the Granny steering wheel and spindle to local Z after measuring the rim normal along local X. Fitted an EU-size plate and two lamp emitters. Remapped four named amber turn sections. | Check full lock left and right from cockpit, headlights at night, rear plate and lamp, and engine sound under steady and changing throttle. |
| Tesla Model S P85D | Rebased the steering rig using the same rim-plane check. Added the canonical stock rim path and a US-size plate with two lamp emitters. | Check full lock in cockpit, rear plate and lamp, and entry to the showroom again. |
| Caparo T1 | Mapped two local symbol materials to the native symbol shader and the local no-scrape paint to FH4 standard paint. Used the standard v27 chassis profile for comparison with v29. The rear scan found no verified plate recess. | Check showroom entry first, then dash, body paint and low-speed curb contact if it loads. |
| Lotus E23 | Added the canonical rear rim path as an alias of the authored E21 rear model. Used the standard v27 chassis profile for comparison with v29. Retained the race-car rear body. | Check showroom entry, then rendered wheels and low-speed curb contact if it loads. |

The steering change preserves Modelbin geometry, Granny joint origins, unrelated joint binds and source clips. The two rebased rigs require the local blendergranny decoder. Set `EXPANDED_GARAGE_GRANNY_TOOLS` to its checkout if it is outside `.scratch/phase7/toolchain/blendergranny`. The measured Aztek rim is already normal to local Z. Caparo and E23 lacked a sufficiently planar selection under the same check, so their rigs retain the source. Gameplay still needs to establish that the wheel animation uses the adjusted Granny basis at full lock.

The XMA2 compiler now selects points at least 65 RPM apart and phase-aligns neighbouring sweep segments before fading. The Celica source tracks had no silent intervals in the sampled windows. Its compiled grid omits 1472, 3109, 5559 and 6526 RPM in the exhaust and 2010 RPM in the intake. The recording identities and omissions are in the receipt. Native events and mixers are the same as in the pilot, and off-throttle audio still uses filtered source recordings. The spacing and sweep changes are FM6-specific.

The updated standalone build passed `verify-fm6` against the original pilot preimages, covering 40 files and five vehicles. Its compiled catalogue has the same SHA-256 as the previous pilot. The installed pilot matches the FM6 source byte-for-byte for 126 of 128 Granny files. The two exceptions are the documented steering rigs. The existing ten-car FM7 package passed verification of 65 hashes and reported zero unresolved dependencies.

The live follow-up `fm6-runtime-01` applies five car archives, 20 sound packs and the mount manifest. All 26 installed payloads and their backups passed hash checks. An isolated install and rollback restored all 26 preimages. The live GameDB, localization, engine and car-event mappings, and the five sampled FM7 archives retained their hashes. The two previous v29 profiles remain in the installation backups. With the game closed, `overlay-rollback --host game/ForzaHorizon4 --name fm6-runtime-01` restores the previous pilot payloads. The follow-up is statically verified and awaits gameplay.

