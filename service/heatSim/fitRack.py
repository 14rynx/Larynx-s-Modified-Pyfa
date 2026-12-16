# =============================================================================
# Copyright (C) 2026 Larynx Austrene
#
# This file is part of pyfa.
#
# pyfa is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# pyfa is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with pyfa.  If not, see <http://www.gnu.org/licenses/>.
# =============================================================================

"""Collects everything the heat simulator needs about one rack of a fit."""

from dataclasses import dataclass, field
from typing import List

from eos.const import FittingModuleState, FittingSlot
from service.transientFit import makeTransientCopy, recalc

from .simulator import RackParams, SimModule


RACK_SLOTS = (FittingSlot.HIGH, FittingSlot.MED, FittingSlot.LOW)

_RACK_ATTRS = {
    FittingSlot.HIGH: ('heatAttenuationHi', 'heatDissipationRateHi'),
    FittingSlot.MED: ('heatAttenuationMed', 'heatDissipationRateMed'),
    FittingSlot.LOW: ('heatAttenuationLow', 'heatDissipationRateLow')}


@dataclass
class RackData:
    slot: FittingSlot
    params: RackParams
    modules: List[SimModule]
    # Per position: overheated in the fit / active (cycling) in the fit
    overheatedInFit: List[bool] = field(default_factory=list)
    activeInFit: List[bool] = field(default_factory=list)
    # Changes whenever rack contents change, to know when manual schedule edits can be kept
    signature: tuple = ()
    filledSlots: int = 0
    totalSlots: int = 0


def filledSlots(fit):
    """
    (online modules in high/mid/low slots, all high/mid/low/rig slots), same as the Heat column. Their ratio
    scales heat damage chances.
    """
    total = int(sum(fit.getNumSlots(s) for s in (*RACK_SLOTS, FittingSlot.RIG)))
    filled = sum(
        1 for mod in fit.modules
        if not mod.isEmpty and mod.slot in RACK_SLOTS and mod.state != FittingModuleState.OFFLINE)
    return filled, total


def filledChanceModifier(fit):
    filled, total = filledSlots(fit)
    if not total:
        return 1.0
    return min(1.0, filled / total)


def _rackIndices(fit, slot):
    return [i for i, mod in enumerate(fit.modules) if mod.slot == slot]


def _canOverheat(mod):
    return not mod.isEmpty and mod.isValidState(FittingModuleState.OVERHEATED)


def extractRack(fit, slot, factorReload=None):
    indices = _rackIndices(fit, slot)
    attenuationAttr, dissipationAttr = _RACK_ATTRS[slot]
    ship = fit.ship
    params = RackParams(
        startHeat=0.0,
        attenuation=ship.getModifiedItemAttr(attenuationAttr) or 0.0,
        shipChanceModifier=1.0,
        filledChanceModifier=filledChanceModifier(fit),
        heatGenerationMultiplier=ship.getModifiedItemAttr('heatGenerationMultiplier') or 0.0,
        dissipationRate=ship.getModifiedItemAttr(dissipationAttr) or 0.01)

    # Cycle times and heat attributes depend on module state (overload bonuses), so read them from a
    # throwaway copy of the fit, once with all modules of the rack overheated and once running normally
    copy = makeTransientCopy(fit)
    heatable = [i for i in indices if _canOverheat(copy.modules[i])]
    activatable = [
        i for i in indices
        if not copy.modules[i].isEmpty and copy.modules[i].isValidState(FittingModuleState.ACTIVE)]

    for i in heatable:
        copy.modules[i].state = FittingModuleState.OVERHEATED
    recalc(copy, factorReload=factorReload)
    hot = {}
    for i in indices:
        mod = copy.modules[i]
        if mod.isEmpty:
            continue
        hot[i] = {
            'cycle': (mod.rawCycleTime or 0) / 1000,
            'heatGeneration': mod.getModifiedItemAttr('heatAbsorbtionRateModifier') or 0.0,
            'heatDamage': mod.getModifiedItemAttr('heatDamage') or 0.0,
            'hp': mod.getModifiedItemAttr('hp') or 40.0}

    for i in activatable:
        copy.modules[i].state = FittingModuleState.ACTIVE
    recalc(copy, factorReload=factorReload)

    modules = []
    overheatedInFit = []
    activeInFit = []
    for i in indices:
        orig = fit.modules[i]
        mod = copy.modules[i]
        if orig.isEmpty:
            modules.append(SimModule(name='', present=False))
            overheatedInFit.append(False)
            activeInFit.append(False)
            continue
        h = hot[i]
        modules.append(SimModule(
            name=orig.fullName if orig.isMutated else orig.item.name,
            present=True,
            heatGeneration=h['heatGeneration'],
            heatDamage=h['heatDamage'],
            hp=h['hp'],
            coldCycleTime=(mod.rawCycleTime or 0) / 1000 if i in activatable else 0.0,
            hotCycleTime=h['cycle'] if i in heatable else 0.0,
            canOverheat=i in heatable and h['cycle'] > 0,
            shotsBeforeReload=mod.numShots if i in activatable else 0,
            reloadTime=(mod.reloadTime or 0) / 1000,
            reactivationDelay=(mod.reactivationDelay or 0) / 1000))
        overheatedInFit.append(orig.state == FittingModuleState.OVERHEATED)
        activeInFit.append(orig.state >= FittingModuleState.ACTIVE)

    signature = tuple(
        (fit.modules[i].itemID, fit.modules[i].state, round(m.hotCycleTime, 6), round(m.coldCycleTime, 6),
         m.shotsBeforeReload)
        for i, m in zip(indices, modules))
    filled, total = filledSlots(fit)
    return RackData(
        slot=slot, params=params, modules=modules, filledSlots=filled, totalSlots=total,
        overheatedInFit=overheatedInFit, activeInFit=activeInFit, signature=signature)
