# Fleet build: registry, runs, merge

Answer to the fleet05 reproducibility audit (`.scratch/fleet05-review/REPORT.md`, 2026-12-14).

## Registry

`expanded_garage/fleet/fleet05.json` (schema `expanded-garage-fleet-registry`, version 1) lists every group that
makes up the installed fleet: the five waves, the `rebuild_pilots.sh` groups (fleet-ao, cayman, fm3-unique, m20b)
and the FH1 Apollo S (`apollo-fh1`, until now only in `rebuild_apollo_fh1.sh`). Per group: adapter, its own ID
registry (IDs stay as installed), baseline preimages, adapter inputs and environment; per car: source key, source
id, CarID, FH4 MediaName and IR. `exceptions.audio_mapping` is the journal of live engine-mapping entries the
builds do not produce (Saab 99 FMOD overlay, Saleen S281 granular engine, Cayman S pilot entry).

    python -m expanded_garage.fleet_run check  --registry expanded_garage/fleet/fleet05.json
    python -m expanded_garage.fleet_run verify --registry expanded_garage/fleet/fleet05.json --registry-outputs

`verify` fails unless every group is present, every registered car was built exactly once with its CarID and
MediaName, the archive is literally `<MediaName>.zip` and matches its build.json hash, Data_Car holds it once, audio
owners (exact names from audio.json, engine swaps included) are unique, and no shipped path is built differently
by two groups (unchanged files included).

## Runs (extract / compile separate)

    python -m expanded_garage.fleet_run build --registry R --run F:/.../runs/<id> [--groups a,b] [--allow-unstamped-ir]

One new folder per run (`<run>/<group>/fleet`), never reused. `run.json` records the git HEAD, a digest of local
changes under `expanded_garage/`, input digests (ID registries, baselines, dash media, IR vehicle.json) and the
command and environment per group. Any failed group or verification error exits non-zero and leaves no `READY`;
a `--groups` run is marked partial and is not accepted where a full fleet is required. Unknown or repeated group
names are an error, never an empty selection.

IR freshness (stamp version 2, `extract-stamp.json`): the extraction writes the stamp itself once it succeeded
(`expanded_garage extract/import` do; an external stager must call `fleet_run.stamp_extraction` at its end). The
stamp binds the extractor code (`fleet_run.EXTRACTORS`, pilot stagers found in the registry's `{repo}` checkout),
the IR content (every file but the stamp), the source files named by vehicle.json's asset sources (size, mtime,
sha256) and declared dependencies (e.g. the FM3 gauge reference IR). `ir-status` reports current / stale /
modified / input-changed / input-missing / dependency-changed / unstamped. There is no hand stamp: a legacy IR
becomes current only through

    python -m expanded_garage.fleet_run prove-ir --game fm4 --ir <ir> -- python -m expanded_garage extract ... --out {out}

which re-extracts into a new folder and stamps the IR only when the result is byte-identical. A build refuses
every IR that is not current, unstamped legacy IRs excepted with `--allow-unstamped-ir` (recorded in run.json).
`fleet_run.write_done/done_is_current` replace `run_wave.py`'s bare `done` marker with one keyed by what it was
made from.

The environment of a compile is the registry's: converter switches (`EXPANDED_GARAGE_*`, `FM2_`/`FM3_`/`FM4_`/
`FH1_`) are dropped from the operator's shell before `BASE_ENV` and the group's env are applied
(rebuild_pilots.sh exported `FM3_AUDIO_DONOR=native` for every pilot and blanked it for cayman by hand).

READY seals the run: registry digest, run.json digest, verify.json digest and the digest of every artifact of every
group. `fleet_run.check_run` is what plan, package and record accept: a sealed READY of this registry file holding
the requested groups (all of them, from a full run, when none are named), every artifact as sealed. Runs made
before the seal (a bare READY) are refused: rebuild them.

## Adapters

`compile-fleet --adapter fm2|fm3 [--adapter-option dash_media=... --adapter-option dash_media_sha256=...]` carries
what `FM2_M20b_Pilot/compile_fm2.py` and `FM3_Cayman_Pilot/compile_cayman.py` patched in. The adapter refuses a
fleet with IRs of another game (the hooks are process-wide) and restores the hooks afterwards. The FM3 dash media is
an explicit, pinned input (rebuild_rims.py took the first non-empty folder). The pilot's Cayman GTS audio override
is not carried: it no longer matched `fh4_audio.donor` and no build used it. wingUp stays out of FM3 scenes as
before (retained in the IR only).

Parity (2026-12-14, HEAD 6ea5d6b + this branch): m20b, cayman and fm3-unique built through the adapters are byte
identical to fleet05's rebuild-pilots (archives, gamedb.sqlite, database-graph.json, zipmanifest.xml, audio.json).
Run `test_adapters.ParityTests` with `EXPANDED_GARAGE_PARITY=<new root>;<reference root>`. Keep the pilot entry
points until the waves have been rebuilt the same way.

## Merge, package, record

    python -m expanded_garage.fleet_merge state-init --registry R --state S --live-root GAME --label fleet05
    python -m expanded_garage.fleet_merge plan    --registry R --state S --run RUN --live-root GAME --out DIR [--groups a,b]
    python -m expanded_garage.fleet_merge package --registry R --state S --run RUN --live-root GAME --plan DIR
    (publish: refresh_overlay with DIR/pairs.txt, outside these tools)
    python -m expanded_garage.fleet_merge record  --registry R --state S --run RUN --live-root GAME --plan DIR --label L

Plan version 3 adds CarEventMapping.xml (ForzaVista door, hood, trunk and starter sounds,
`fh4_audio.forzavista_entries`) to the shared resources: the planned groups' cars get an entry from the native car
whose engine event they play; an existing entry is replaced only where this merge changed the car's engine
mapping. The exception journal is checked by the plan: every journal entry must come out byte for byte as live,
and no shipped file may be one of its engine packs or an FMOD bank; otherwise it is a conflict.

Package integrity: `expected` and `changes` must follow from the plan artifacts and `live_before`; every shipped
file must be the sealed run's. record needs the package: package.json pins plan.json and each pair's digest,
pairs.txt lists exactly those pairs, the pairs are exactly the plan's, wrapped pairs decrypt to the planned
plaintext, and after the publish each live file equals its pair.

All but state-init decrypt the live database and zipmanifest themselves with the pinned ForzaCryptoTool
(`--crypto`, digest `fh4_installer.CRYPTO_SHA`).

State (version 2, one entry per group): the fleet folder of the group's last installed build and the digest of
every artifact of it. state-init only creates a new file, and only when every file each group builds reads back
from the game. A legacy state file is refused.

plan: refused (nothing written) unless `check_run` accepts the run. Each group is merged three-way against its
own last installed build: rows as multisets, mapping entries by exact owner, files with owner checks, a retirement
list, English string tables keyed; a group without a base, or whose base folder no longer matches its recorded
digests (baseline drift), is a conflict. The expected zipmanifest is the live one with every candidate archive's
mount directory set (refresh_overlay's patch, byte for byte); an archive without a mount (a new car) is a conflict.
plan.json pins the registry, the run (READY and run.json digests), the state file, each live input before (wrapped
and decrypted database and manifest, mapping, EN, every file the groups build), the four merged artifacts
(new.sqlite, CarEngineEventMapping.xml, EN.zip, zipmanifest.xml), ship / retire / kept-live files and conflicts.

package (build only): refused when the plan has conflicts, is not current (registry, run, state, base drift,
artifacts), when anything live changed since the plan, when a shipped file changed, or when files would have to be
retired (refresh_overlay cannot delete). It wraps the merged database and manifest with the live files as originals,
checks that each decrypts back to the planned plaintext, and writes pairs.txt and package.json.

record: refused unless the plan is clean and current as above; then the game is read back: decrypted database and
zipmanifest, mapping and EN against the planned artifacts, every file each planned group builds against the build
(or the live digest the plan kept), retired files gone. Only when all of it matches are all planned groups
recorded, in one atomic write (temporary file, fsync, rename); otherwise nothing changes. A plan cannot be recorded
twice (the state it was made against has moved).

## Diff against the installed fleet

    python -m expanded_garage.fleet_diff --registry R --run RUN --live-root GAME --out DIR [--groups a,b]

Per car, the built archive against the installed one by channel: animation (Granny clip tracks where they parse,
graph and skeleton names), materials (each model's MatI -> library material, textures, livery masks), LOD (meshes
and triangles per LOD mask and draw range), geometry, lights, rig, AO; audio (the car's exact engine-mapping
entries and engine packs; exception-journal entries are listed as kept); upgrades (the car's List_Upgrade* rows by
Ordinal, CarID and its engine, drivetrain and body ids, with changed columns) and its Data_Car row against the
installed database. With `--state`, each car's build.json is compared with its installed build's: new fallbacks
(material fidelities that are not the source's own art, diagnostic materials, unresolved motion roles, upgrade
variants kept in the IR only, lost graph clips). Losses are listed apart, at car level: fewer triangles at a LOD
mask (beyond 1%) or removed models, MatI names no longer on any model, removed or no-longer-parsing animation
members and graph names, dropped mapping entries or own engine packs replaced, engine packs the build no longer
makes (journal cars excepted), upgrade tables with rows removed. diff.json and diff.md; read-only.

## Old entry points

| old | now |
| --- | --- |
| rebuild_rims.py (waves), rebuild_pilots.sh, rebuild_apollo_fh1.sh | `fleet_run build --groups ...` |
| compile_fm2.py / compile_cayman.py wrappers | `compile-fleet --adapter fm2 / fm3` (registry adapter) |
| run_wave.py `done` | `write_done` / `done_is_current` |
| fleet_db_install.py merge + dbinstall-last.json | `fleet_merge plan` + per-group state |
| fleet_db_install.py encrypt + pairs.txt | `fleet_merge package` |
| hash check after refresh_overlay | `fleet_merge record` |

Dry run (2026-12-14, 91337a5): `fleet_run build --groups apollo-fh1,m20b,cayman,fm3-unique,fleet-ao` READY (16
cars); plan against the live game with the state-init'ed fleet05 state: m20b, cayman, fm3-unique and fleet-ao
byte-identical to the installed builds (nothing to ship), apollo-fh1 ships its archive, 3 upgrade-table deltas,
its own mapping entry and its own mount (the FM4 Apollo untouched); 0 conflicts. package wrapped the database and
manifest (readback OK) into F:; record without a publish refused all four shared/file checks and left the state
and the game unchanged.

Not covered yet: the waves have not been rebuilt through `fleet_run build` (pilots and the FH1 Apollo have, see the
stage-2 report); fleet_db_install.py's ForzaVista CarEventMapping entries (codex/x360-gauges-sound) are not merged
here; new cars (no mount yet) still go through the package installer.
