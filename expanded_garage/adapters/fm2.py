"""FM2 adapter (was FM2_M20b_Pilot/compile_fm2.py): the FM2 shift system as authored in the source Data_Car and the
FM2 race-bumper label 54 for part type 35."""

from __future__ import annotations

from dataclasses import replace

from .. import fh4_db_compiler, fh4_scene_contract
from ..fh4_dynamics import NativeDynamicsCompiler

FM2_RACE_BUMPER_LABEL = 54


class FM2DynamicsCompiler(NativeDynamicsCompiler):
    def shift(self, source):
        original = source.ir['sections']['structure']['data'].get('fm2_shift_system')
        if not original:
            return super().shift(source)
        label = original['label'].casefold()
        if label not in self.shift_types:
            return super().shift(source)
        return {'id': self.shift_types[label], 'label': label, 'rule': 'FM2 Data_Car and List_ShiftSystem',
                'inferred': False, 'source': original['provenance'], 'manufacturer_evidence': None}


def fm2_families(families):
    return tuple(replace(family, race_label=FM2_RACE_BUMPER_LABEL) if family.part_type == 35 else family
                 for family in families)


def install():
    saved = (fh4_db_compiler.NativeDynamicsCompiler, fh4_scene_contract.FAMILIES, fh4_db_compiler.FAMILIES)
    fh4_db_compiler.NativeDynamicsCompiler = FM2DynamicsCompiler
    families = fm2_families(fh4_scene_contract.FAMILIES)
    fh4_scene_contract.FAMILIES = fh4_db_compiler.FAMILIES = families

    def undo():
        fh4_db_compiler.NativeDynamicsCompiler, fh4_scene_contract.FAMILIES, fh4_db_compiler.FAMILIES = saved
    return undo
