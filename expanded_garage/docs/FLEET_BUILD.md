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

IR freshness: `python -m expanded_garage.fleet_run stamp-ir --game fm4 <ir>...` writes `extract-stamp.json` (digest
of that game's extractor code, `fleet_run.EXTRACTORS`). A build refuses stale IRs, and unstamped ones unless
`--allow-unstamped-ir` (the run records each IR's status). `fleet_run.write_done/done_is_current` replace
`run_wave.py`'s bare `done` marker with one keyed by what it was made from.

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

## Merge and state (build only)

    python -m expanded_garage.fleet_merge state-init --registry R --state S
    python -m expanded_garage.fleet_merge plan   --registry R --state S --run RUN --live-db <decrypted> \
        --live-mapping <CarEngineEventMapping.xml> --live-root <game folder> --out DIR
    python -m expanded_garage.fleet_merge record --registry R --state S --run RUN --plan DIR/plan.json \
        --live-root <game folder> --label <label>

Each group is merged three-way against its own last installed build (`GroupState`, one entry per group, replacing
the global `dbinstall-last.json` label and the hand-picked `PILOTS` references): rows as multisets, mapping entries
by exact owner, files with owner checks and a retirement list for files a group no longer builds. Live changes
since the last build are kept when the build did not change that item, and are conflicts otherwise unless the
exception journal lists them. `record` moves a group's state only when all its built files read back from the
game. Publishing (encryption, refresh_overlay) stays with the installer.

No-op check against the live game (fleet05 as candidate and base): 0 files to ship, 0 to retire, 0 conflicts, 2
kept-live entries (Saab, S281), database and mapping byte-identical.
