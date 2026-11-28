# Forza Motorsport 7 to Forza Horizon 4

The FM7 importer uses the PC asset tree from FM7 and the native archive and GameDB tools from Expanded Garage. It stages an insert-only FH4 overlay against the supplied local installation. The existing FM2 to FM4 paths still use their own adapters.

The [independent five-car pilot and FM6 format comparison](FM7_INDEPENDENT_PILOT_AND_FM6.md) covers the second FM7 cohort and the source adapter boundaries for FM6.

[Fleet 11](FM7_FLEET11.md) records the ten-car regression, native engine swaps, sound event selection and separately reversible open-wheel collision trial.

## Reproduce the pilot

Run from the workspace with Python 3.12 or later, NumPy, Pillow, the .NET 8 SDK, and a .NET runtime compatible with the local ForzaTech Studio distribution. The bridge uses the installed ForzaTech Studio DLLs and the local compiler. It does not restore NuGet packages or open the Studio GUI.

```powershell
python -B -m expanded_garage import-fm7 `
  --fm7-root 'G:/!Games/Forza Motorsport 7' `
  --fh4-root 'game/ForzaHorizon4' `
  --out '.scratch/fm7-to-fh4/pilot-02'

python -B -m expanded_garage verify-fm7 '.scratch/fm7-to-fh4/pilot-02' `
  --fh4-root 'game/ForzaHorizon4'
```

Use repeatable `--car <FM7 MediaName>` to choose a different manifest of cars. An import requires a new output directory. It rejects existing target media names, archives, and unexpected versions. The receipt lists the relative paths, expected preimage hashes, and output hashes. Use the supplied FH4 installation and the matching overlay files. Do not transplant a wrapped GameDB or manifest onto another installation. The test host can be prepared without starting either game.

On the closed offline FH4 test host, apply the verified package with `overlay-apply --host game/ForzaHorizon4 --overlay .scratch/fm7-to-fh4/pilot-02 --name fm7-pilot-02`. Use `overlay-rollback --host game/ForzaHorizon4 --name fm7-pilot-02` before rolling back any older fleet or overlay that supplied the current GameDB and manifest. The overlay journal records all preimages and the exact installed hashes.

## Evidence and conversion

| Record | Paired Honda Civic Type R '97 evidence | FM7 import |
| --- | --- | --- |
| Archive | Both PC games use ZIP central directories. FM7 uses LZX method 21 for most vehicle records. FH4 typically uses deflate with central extra field 0x1123. | Decode and verify FM7 member CRCs. Write native FH4 central offsets and verify the manifest entry. |
| Carbin | Scene version 5 in both. FM7 Motorsport model version 17 has a different tail from FH4 Horizon model version 16. Both use fixed parts, upgrade groups, bone links and local AO references. | Convert the scene dialect, preserve the register of local models and validate upgrade and parent IDs against the imported rows. |
| Modelbin | Grub 1.1 in both. FM7 Mesh 1.8 uses one material index. FH4 Mesh 1.9 uses a four-slot prefix. | Preserve source index data, LOD masks, position/UV transforms, opaque morphs and skin records. Check the diffuse material index in FH4's target slot. |
| VLay and VerB | Both use packed positions, split SNORM normals and UNORM UVs. A matched Civic wheel has source streams up to 28 bytes and native FH4 streams up to 36 bytes. FH4 can add colour and TEXCOORD4. | ForzaTech Studio repacks the stream descriptors and vertex buffers. A separate reader verifies bound stride, range and source semantics byte for byte. Stock FH4 and the conversion can have different layout arrays because the converted layout follows the FM7 draw. |
| Materials and shaders | The Civic shares material paths such as wheel blur, rubber trim and paint. Material instances use nested Grub MATI and MTPR. Native FH4 shader libraries provide target effects. | Preserve FM7 per-draw parameter blocks and local materials. Resolve shared parents against FH4, copy missing source PC swatches locally, and patch path plus texture hash. FM7 shader binaries are not part of the package. |
| Swatchbin | Both use Grub 1.1 TXCB/TXCH PC textures. Some masks and textures match byte for byte. | Keep original texture payloads and mips except where an optional missing layer needs a neutral fallback. Build both FH4 thumbnail archive sizes from FM7 artwork. |
| Skeletons and animation | Native Modelbin and Granny v7 rig and graph containers are present in both. The Civic skeleton files and animation data differ between releases. Thirteen XML members match exactly. | Reuse the source model-space bone data and retain original GR2, GSF, locator and IK files. Verify Granny v7 length and CRC. |
| Lights | FM7 Lights.bin v2 binds named shared presets. FH4 Lights.bin v1 uses indices into a local LDFB preset table. | Resolve FM7 names through the supplied library's LDIB NAME table and emit a per-car FH4 LDFB. Preserve positional and damage transforms and use available FH4 projection textures. |
| Physics | FM7 uses a v14 chassis point cloud. Civic FH4 uses v27 with two cloud roles and an additional assignment region. | Read the source hull, build FH4's stock v27 shell and elevated second cloud, and retain physical measurements in GameDB. |
| Catalogue | The common schema shares names and many units. Its integer enums are not interchangeable. FM7 drag tire 17 is FH4 drift, and FM7 DriftFront suspension 12 is a FH4 truck suspension. | Match suspension subsystem paths and tire purpose, take FH4-only defaults from native records, and verify an insert-only SQLite delta. Preserve source driveline and stock mechanical rows and graphics upgrades with resolved links. |

The paired report records exact source hashes, Mesh counts, VLay elements, byte-identical shared members, and the original versus converted control scene inventory. The fleet receipt records the counts and adaptations for each archive. Conversion logs are kept per car.

## Pilot 03 follow-up

The owner reported that the five pilot-02 vehicles loaded in FH4, with working light and animation actions. Screenshots showed black body and wheel surfaces, a blank ForzaVista action popup, and overlapping registration plates. Pilot 03 was rebuilt from FM7 against the same FH4 catalogue baseline.

- **Vertex inputs.** The native Civic and 959 use FH4 layouts such as `0x47f` on paint and wheels and `0x44e` on windshield draws. The earlier bridge converted only the primary VLay and zero-filled new COLOR0 bytes. In Legacy's front bumper and wheels and the 904 body, source secondary layouts still lacked COLOR0 and TEXCOORD4. The FM7 adapter now completes the applicable FH4 paint, wheel, and glass layouts across all draws. It supplies neutral white for synthesized COLOR0 and safe zero coordinates for synthesized UVs. Draw offsets, strides and shared buffers are updated together. Rereading source and output confirms source position, normal, relevant tangent and UV bytes. Existing texture payloads, animated rig files and light files are byte-identical to pilot 02.
- **ForzaVista.** Native templates supply FH4 `Icon` identifiers and matching `IconPath` values for interaction roles. A comparison of all five archives found 124 new icon bindings across the fleet, with every position, animation action and state condition retained.
- **Registration.** Three cars carry a bound stock plate model. The adapter puts the native FH4 US or UK plate material instances in the existing FM7 slots, retaining the source shape, UVs, LODs, and car-space attachment. IDx and 962C ship without a compatible plate attachment in this set. The runtime fit and absence of double rendering remain visual checks.
- **Audio.** FM7 assigns the Legacy to `SUB_Impreza22b_98`, IDx to `REN_ClioRS_13`, and Odyssey to `HYU_GenesisCoupe_13`. Matching event names and native FH4 banks were verified for all three. The 904 uses FM7's `POR_906_66` bank and the 962C has its own bank with 204 FSB5 subsounds. FH4 has no corresponding native bank for either event. The two FM7 Porsche banks contain samples as well as FMOD event data from the Motorsport project. Recreating FH4-compatible events or mapping source samples onto the FH4 granular engine remains open. Pilot 03 keeps the prior native Carrera RS and 911 Turbo events on those two cars.

The installed `fm7-pilot-03` update contains five car archives, the matching mount manifest, and the audio event map. It layers over `fm7-pilot-02` with verified file hashes. The GameDB and 12 other pilot-02 files are unchanged. Static checks verified archive CRCs, all five mount rows, 8,478 draw records, and 10,595 source/target stream pairs. Runtime appearance and audio of pilot 03 await testing. Restore the previous build by rolling back `fm7-pilot-03` before any older overlay.

## Pilot 04 follow-up

The owner confirmed that pilot 03 recovered the major painted areas and wheels. Remaining reports covered black emblems, grilles and wheel-arch interiors, dark Legacy tuning fog lamps, and excessive winter deposition. The garage thumbnail is pre-rendered artwork imported from FM7 and provides a visual reference for the source car.

- **Shader inputs.** The converter reads native FH4 shader `VDCL` declarations through each draw's parent material. For example, the Odyssey and Legacy frame draws sent UV2 alone (`0x4`) in pilot 03. The native simple-diffuse shader declares `0x44e` in its main pass and this matches the Civic reference. Pilot 04 emits that layout on those frame draws, adds missing inputs to affected badge, chrome, and grille layouts, and checks original vertex and index data. Existing FM7 alpha-test bytes are extended to the FH4 two-byte `ATST` representation, using the draw's translucency bit when its material has a consistent bucket. Legacy and Odyssey emblems also receive authored FM7 textures on the compatible FH4 material slots where the shared swatches differ.
- **Legacy fog lamps.** The three FM7 bumper variants have fog-light models with the same shader parent and byte-identical per-instance parameter blocks, as well as a fog emitter on both sides. The installed candidate keeps the six emitter bindings and the original materials. The upgrade does not request separate tinting. Appearance with the lamps on and off still needs a game comparison.
- **Weather.** Pilot 03 set imported exterior RGB vertex channels to 255. FH4's paint weather pass interprets G as splatter intensity. Pilot 04 uses the existing FH4 geometry-based profile to fill synthesized exterior `COLOR0` from each draw's rest-pose coordinates and the four tire contact heights. The Odyssey body reads a median G of zero in the repaired build, with positive values at the bottom and near the wheels. Glass uses the clean G/B profile observed on native panes. Existing FM7 splatter and wiper masks were retained. There is no in-game snow comparison yet.
- **Audio.** The FM7 906 and 962C banks decode as named FSB5 FADPCM samples. Their engine, exhaust, and intake sample counts are 14/15/15 and 15/30/15 respectively. Each vehicle gets five FH4 emitter ZIPs with mono MS ADPCM, 48 kHz loops and RPM tables. Off-throttle audio is a filtered approximation from those recordings. The base FMOD events and non-engine effects are supplied by FH4. Native event banks and all ten staged packs and mappings were checked offline. [vgmstream FSB5 decoder](https://github.com/vgmstream/vgmstream/blob/master/src/meta/fsb5.c)

`fm7-pilot-04` is installed over `fm7-pilot-03`. The 17-file update includes five rebuilt car ZIPs, ten emitter ZIPs, the manifest, and the audio map. The rollback preimages and all installed hashes were verified. GameDB, animation, and light records are byte-identical to the preceding build. The new rendering and audio are pending in-game verification. Roll back `fm7-pilot-04` first to restore the previous pilot.

## Pilot 05 follow-up

The owner's winter captures show excessive deposition on the right doors of the 904 and Odyssey, an abrupt upper falloff, and deposition on the registration glyphs. The 904 display in FH4 also shows two green spots where the FM7 reference shows the left green indicator by itself.

- **Body and plate weather.** The previous adapter used the Mesh referenced-vertex count as a contiguous slice starting at the vertex-buffer binding offset. It now derives the span from the actual index buffer, adds the draw's base vertex and writes only indexed rows. The position used for weather is decoded from each draw and transformed by its rest-pose bone. The candidate repaints both sides and both plate layers, and rebuilds the splatter mask from the stock paint triangles in authored TEXCOORD3. The FH4 mask is BC1 with 10 mips at 512×512. The slope now extends up to 0.88 m above the wheel contact height for a lighter transition above the sills. Original UVs are retained for the livery, and both number layers use a common ground reference. The plate glyph median G fell from 255 to 32, with the base median at 25. Low-door median G is 49 on both sides of the 904 and 40 on both sides of the Odyssey.
- **904 RPM lamps.** The original XAML keeps the left green lamp active on the normalized tachometer range `[0.600, 0.844)` and the right red lamp on `[0.844, 1.000]`. The original gauge geometry maps the two lamps to separate sprite positions. FM7's straight-alpha RGBA swatches contain bright RGB under transparent borders. The FH4-native 906 uses premultiplied RGB and TXCH color profile 2. Converting the referenced UI swatches reproduces the four native 906 files byte for byte. The original XAML, geometry, lens textures, and tachometer thresholds are retained. [Premultiplied alpha](https://learn.microsoft.com/en-us/windows/win32/learnwin32/using-color-in-direct2d)

The installed `fm7-pilot-05` update includes five car ZIPs and the mount manifest over pilot 04. Installed hashes and rollback preimages were checked. The bank and catalogue files are inherited from pilot 04. Offline validation covers all five rebuilt archives and the authored indicator states. The regression suite passed 102 tests with the long legacy FM4 rig compilation test excluded. The winter appearance and the green-to-red transition still require a run in FH4.

## Pilot 06 follow-up

The owner confirmed the 904's tachometer lamps and snow accumulation from pilot 05 in FH4. The nighttime comparison brought out the absent 904 headlamp beam, illuminated upper sections of the split lenses, and repeaters illuminated with the running lights.

- **Road projection.** The 904 source has a front projector on each side with flags `0x20046` and no companion low-beam record. The stock FH4 Porsche 906 and 917 use independent `0x10047` and `0x20047` records with FH4 projection parameters. The converter uses the native paired templates per physical side, adds a missing mode and retains the source tint and attachment transforms, including damage transforms. Both FH4 projection swatches resolve in the target library.
- **Split lenses.** The FM7 models already define separate halves. The converter identifies aligned adjacent lens sections using their indexed geometry and authored light functions. The lower front sections follow the low beam, the lower red rear sections retain tail or combined tail/brake control, and the upper sections follow the turn function. The 904's main front reflector and bulb are at a separate location behind the lower lamps. They now receive the FH4 headlamp function and native exposure override. Source RGB parameters, UVs, mask textures, and geometry are retained.
- **Repeaters.** The shared pass moves headlamp-bound body and mirror repeater materials to FH4's turn channel. The 904, Legacy, Odyssey and 962C have matching inputs. The IDx has no matching headlamp-bound repeater in this set. Auxiliary amber flare emitters that used the running-light state on the split front lamps and Odyssey fender repeaters were removed. Bulb and lens emission remain in the original meshes.

The rebuilt fleet was compared against pilot 05 at archive and material level. The 904, IDx and 962C received two projection modes per side. The Legacy and Odyssey retained their existing combined projection records. The overlay was installed with five car archives and the manifest over pilot 05. Installed and rollback hashes were verified. The regression run passed 104 tests with the long legacy FM4 rig compilation test excluded. In-game verification of the projected beam, front and rear sections, and repeaters on pilot 06 is pending.

## Pilot 07 follow-up

The owner's pilot 06 screenshots show the 904 road beam and lower rear lamp sections working in FH4. In the FM7 comparison, the 904's small rear lenses are dark even in reverse. They have no dedicated FM7 light-rig emitter. The converter keeps the paired rear bumper lens material and mask, moves it off the headlight function and applies a zero emission exposure override.

The Legacy's front outer and rear upper sections each carry FM7 selector `71`. On each side an `amber_halogen` emitter with flags `0x47` overlaps those indexed lens and bulb draws. The shared converter identifies these sections by attachment family and geometry, assigns the FH4 turn function (`70`), and omits the matched amber glow emitter. The red lower tail and brake controls, reverse lamps, and headlamp projectors retain their original records. The 962C also matches this source pattern. Rigs with LOD overrides retain their emitter order because the override indexing has yet to be verified.

All five cars rebuilt with zero unresolved asset references. The installed `fm7-pilot-07` overlay contains the three changed car archives and the mount manifest. The installer verified all four payload hashes and their rollback preimages. Archive comparison verified the retained emitter records and unchanged non-material model chunks. The regression run passed 105 tests with the long legacy FM4 rig compilation test excluded. The pilot 07 lamp changes still require in-game verification.

## Porsche 962C audio follow-up

The installed 962C uses its FM7 bank for the RPM recordings and the FH4 `POR_911Turbo_82` event for the mixer and auxiliary effects. The source bank's exhaust recordings at 2036 and 2065 RPM differ by 5.8 dB RMS. The intake recordings at 2000 and 2500 RPM differ by 13.6 dB RMS. The previous converter applied one peak-based gain to each entire track, preserving both steps.

The FM7 importer now limits changes in RPM-loop RMS level to 4 dB per 500 RPM before encoding. It adjusts each loop by a constant gain and applies common peak headroom per track. The native FMOD binding, RPM breakpoints, cycle counts and source recordings are retained. Off-throttle and sweep files are regenerated from the adjusted loops. The FM4 audio path uses its existing processing.

Decoding the staged ADPCM yielded maximum adjacent on-throttle steps of 4.00 dB for intake (previously 13.66 dB) and 2.72 dB for exhaust (previously 5.87 dB). The off-throttle steps also fell for all five emitters. The 22 FM7 and shared audio tests passed. The `fm7-pilot-08-962c` overlay installs only five 962C engine packs. Installed payloads and rollback preimages match their hashes. In-game listening remains pending.

## Pilot results

| FM7 source | FH4 ID | Modelbins | Mesh records | Vertex stream pairs | Granny containers |
| --- | ---: | ---: | ---: | ---: | ---: |
| 2005 Subaru Legacy B4 2.0 GT | 379 | 111 | 2,149 | 2,614 | 18 |
| 2015 Nissan IDx NISMO | 2213 | 81 | 1,458 | 1,811 | 10 |
| 2018 Honda Odyssey | 2858 | 109 | 2,316 | 3,061 | 17 |
| 1964 Porsche 904 Carrera GTS | 2747 | 71 | 1,195 | 1,457 | 8 |
| 1987 Porsche 962C | 540 | 66 | 1,360 | 1,652 | 10 |

The control converted 2,167 Mesh records and validated 2,620 vertex stream pairs. Fifty-nine common swatches and thirteen common XML files matched byte for byte between the two original Civic archives. The pilot has 20 staged files, including ten thumbnail archives. The asset audit found zero unresolved material, Swatchbin and local Modelbin references. SQLite integrity, insertion-only semantics, native ZIP directories, package hashes and wrapped database and manifest readbacks passed. Forty tests passed across the FM7 importer and existing archive, livery, audio, native-default and surface-detail code.

## Boundaries and runtime validation

- Target material names are verified against the mounted FH4 libraries. This does not establish lighting, blending, or the appearance of every shader permutation on screen.
- The bridge drops TANGENT2 on one stream pair per pilot when converting the wider FM7 layout to the FH4 profile. Original position, normal, UV, and the retained tangent streams passed byte-level comparison.
- Missing Porsche 904 optional source texture slots are recorded explicitly. Transparent opacity and flat-normal fallbacks cover absent decorative layers. A referenced but absent plate AO swatch receives a neutral map.
- FM7's ground and per-part AO swatches remain present. The import does not generate the additional Horizon vehicle AO volume. FM7's damage and morph payloads are preserved where present. FH4 dirt, wetness and damage effects require a runtime comparison.
- FH4 uses native engine events selected by cylinder count, engine configuration, aspiration, manufacturer and actual peak power. Original FM7 packed engine sound has no supported FH4 event conversion in this importer.
- Engine and drivetrain swaps without an equivalent target record are omitted and counted. Stock powertrain, performance upgrade rows and supported visual variants are included. FH4-specific tuning limits and the generated collision envelope need a drive test.
- The FH4 graph scheduler, analogue instruments, opening panels, lamp activation and LOD switching still require a game test. No runtime compatibility claim is made.

## References

- [ForzaTech Studio conversion tool](https://github.com/D3FEKT/ForzaTechStudio/blob/Main/docs/conversion-tool.md)
- [ForzaTech Studio Carbin schema notes](https://github.com/D3FEKT/ForzaTechStudio/blob/Main/docs/carbin-editor.md)
- [ForzaTech extraction tools and binary patterns](https://github.com/Doliman100/ForzaTech-extraction-tools)
