"""Source-game adapters for compile-fleet: the behaviour the FM2 and FM3 pilot entry points used to patch in
(FM2_M20b_Pilot/compile_fm2.py, FM3_Cayman_Pilot/compile_cayman.py), now in the shared CLI with explicit inputs.

An adapter is chosen per fleet group (fleet registry `adapter`, compile-fleet --adapter). It patches converter
hooks for the whole process, so every IR of the group must come from the adapter's source game; `install` checks
that and returns an undo callable (tests and in-process callers restore the hooks)."""

from __future__ import annotations

from pathlib import Path

ADAPTERS = ("native", "fm2", "fm3")


def install(name: str, source_games, options: dict | None = None):
    """Patch the hooks of adapter `name` for IRs of `source_games`; returns a callable that restores them."""
    options = dict(options or {})
    games = {g.casefold() for g in source_games}
    if name == "native":
        if options:
            raise ValueError(f"native adapter takes no options: {sorted(options)}")
        return lambda: None
    if name not in ADAPTERS:
        raise ValueError(f"unknown adapter {name!r} (known: {', '.join(ADAPTERS)})")
    if games != {name}:
        # The hooks are process-wide (race label 54, the FM3 speed-needle fit, wingUp): a mixed fleet would apply
        # one game's rules to another game's cars.
        raise ValueError(f"adapter {name} needs a fleet of {name} IRs only, got {sorted(games)}")
    if name == "fm2":
        from . import fm2
        if options:
            raise ValueError(f"fm2 adapter takes no options: {sorted(options)}")
        return fm2.install()
    from . import fm3
    return fm3.install(**options)


def parse_options(pairs) -> dict:
    options = {}
    for pair in pairs or ():
        key, sep, value = pair.partition("=")
        if not sep or not key:
            raise ValueError(f"adapter option must be KEY=VALUE: {pair!r}")
        if key in options:
            raise ValueError(f"adapter option {key} given twice")
        options[key] = Path(value) if key == "dash_media" else value
    return options
