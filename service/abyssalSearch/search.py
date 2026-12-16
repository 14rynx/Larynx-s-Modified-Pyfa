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

"""
Search for abyssal modules which replace modules of a fit, an in-pyfa version of the splash bot's
abyssal_anything command. Candidates are evaluated on a throwaway copy of the fit, so every stat is the
real, fitted value (skills, ship bonuses, stacking penalties...).

Searching for a set (e.g. two shield boosters) works like this:
1. every candidate is evaluated alone, replacing the first selected module of its type;
2. sets are scored from those single results: module stats and price are summed, fit stats are estimated
   by adding up each candidate's change against the original fit (exact for CPU/powergrid);
3. the best sets according to that estimate are recalculated with all modules fitted at once, and filtered
   and sorted again by the exact values.
"""

import heapq
import itertools
import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import eos.db
from eos.saveddata.module import Module
from logbook import Logger
from service.transientFit import makeTransientCopy, recalc, setOwner

from .mutamarket import Candidate
from .stats import KIND_FIT, KIND_MODULE, KIND_PRICE, collectFitStats, collectModuleStats

pyfalog = Logger(__name__)

SCOPE_TOTAL = 'total'
SCOPE_EACH = 'each'

# How many sets to recalculate exactly per result shown
VERIFY_FACTOR = 4
# Above this many sets, only the best candidates of each type get combined
COMBINATION_LIMIT = 300000


def abyssalTypeFor(mod):
    """Abyssal type the module can be replaced with, or None."""
    if mod is None or mod.isEmpty or mod.item is None:
        return None
    if mod.isMutated:
        return mod.item.ID
    for mutaplasmid in mod.item.mutaplasmids:
        if mutaplasmid.resultingItem is not None:
            return mutaplasmid.resultingItem.ID
    return None


@dataclass
class Constraint:
    stat: object  # StatDef
    minimum: Optional[float] = None
    maximum: Optional[float] = None
    scope: str = SCOPE_TOTAL

    def accepts(self, value):
        if value is None:
            return True
        if self.minimum is not None and value < self.minimum:
            return False
        if self.maximum is not None and value > self.maximum:
            return False
        return True


@dataclass
class Evaluated:
    candidate: Candidate
    moduleStats: Dict[str, float] = field(default_factory=dict)
    fitStats: Dict[str, float] = field(default_factory=dict)

    def value(self, stat):
        if stat.kind == KIND_PRICE:
            return self.candidate.price
        if stat.kind == KIND_MODULE:
            return self.moduleStats.get(stat.key)
        return self.fitStats.get(stat.key)


@dataclass
class ResultSet:
    members: Tuple[Evaluated, ...]
    positions: Tuple[int, ...]
    stats: Dict[str, float]
    exact: bool

    @property
    def price(self):
        return self.stats.get('price')


def buildModule(candidate, original):
    """Mutated module from a candidate, taking over state, charge and such from the module it replaces."""
    item = eos.db.getItem(candidate.typeID)
    baseItem = eos.db.getItem(candidate.sourceTypeID)
    mutaplasmid = eos.db.getDynamicItem(candidate.mutaplasmidID)
    if item is None or baseItem is None or mutaplasmid is None:
        return None
    try:
        mod = Module(item, baseItem, mutaplasmid)
    except ValueError:
        return None
    for attrID, mutator in mod.mutators.items():
        if attrID in candidate.mutations:
            mutator.value = candidate.mutations[attrID]
    if original is not None and not original.isEmpty:
        if mod.isValidState(original.state):
            mod.state = original.state
        else:
            mod.state = mod.getMaxState(proposedState=original.state)
        if original.charge is not None and mod.isValidCharge(original.charge):
            mod.charge = original.charge
        mod.spoolType = original.spoolType
        mod.spoolAmount = original.spoolAmount
    return mod


class FitEvaluator:
    """Swaps candidates into a throwaway copy of the fit and reads stats. GUI thread only (uses eos)."""

    def __init__(self, fit, moduleStatDefs, factorReload=None):
        self.fit = fit
        self.moduleStatDefs = moduleStatDefs
        self.factorReload = factorReload
        self.copy = makeTransientCopy(fit)
        self.originals = {}
        recalc(self.copy, factorReload=factorReload)
        self.baseFitStats = collectFitStats(self.copy)

    def originalStats(self, position):
        return collectModuleStats(self.copy.modules[position], self.moduleStatDefs)

    def _swapIn(self, assignments):
        for position, candidate in assignments:
            if position not in self.originals:
                self.originals[position] = self.copy.modules[position]
            mod = buildModule(candidate, self.fit.modules[position])
            if mod is None:
                self._restore()
                return False
            self.copy.modules.replace(position, mod)
            setOwner(self.copy, mod)
        return True

    def _restore(self):
        for position, mod in self.originals.items():
            if self.copy.modules[position] is not mod:
                self.copy.modules.replace(position, mod)

    def evaluate(self, assignments):
        """assignments: [(fit position, Candidate)]. Returns ({position: module stats}, fit stats) or None."""
        try:
            if not self._swapIn(assignments):
                return None
            recalc(self.copy, factorReload=self.factorReload)
            moduleStats = {
                position: collectModuleStats(self.copy.modules[position], self.moduleStatDefs)
                for position, _ in assignments}
            fitStats = collectFitStats(self.copy)
            return moduleStats, fitStats
        finally:
            self._restore()

    def evaluateSingle(self, position, candidate):
        result = self.evaluate([(position, candidate)])
        if result is None:
            return None
        moduleStats, fitStats = result
        return Evaluated(candidate=candidate, moduleStats=moduleStats[position], fitStats=fitStats)


def passesEach(evaluated, constraints):
    for constraint in constraints:
        if constraint.scope != SCOPE_EACH or constraint.stat.kind == KIND_FIT:
            continue
        if not constraint.accepts(evaluated.value(constraint.stat)):
            return False
    return True


def passesTotal(stats, constraints):
    for constraint in constraints:
        if constraint.scope == SCOPE_EACH and constraint.stat.kind != KIND_FIT:
            continue
        if not constraint.accepts(stats.get(constraint.stat.key)):
            return False
    return True


def combineStats(members, baseFitStats, fitStatKeys):
    """Estimated stats of a set from single evaluations."""
    stats = {'price': sum(m.candidate.price for m in members)}
    for member in members:
        for key, value in member.moduleStats.items():
            stats[key] = stats.get(key, 0) + value
    for key in fitStatKeys:
        base = baseFitStats.get(key)
        if base is None:
            continue
        if isinstance(base, float) and math.isinf(base):
            # Cap stable can not be added up, best guess: stable only if stable with every module alone
            values = [m.fitStats.get(key) for m in members]
            stats[key] = math.inf if all(v is not None and math.isinf(v) for v in values) else min(
                (v for v in values if v is not None), default=base)
            continue
        total = base
        for member in members:
            value = member.fitStats.get(key)
            if value is None or (isinstance(value, float) and math.isinf(value)):
                continue
            total += value - base
        stats[key] = total
    return stats


def exactStats(members, positions, moduleStatsByPos, fitStats):
    stats = {'price': sum(m.candidate.price for m in members)}
    for position in positions:
        for key, value in moduleStatsByPos[position].items():
            stats[key] = stats.get(key, 0) + value
    stats.update(fitStats)
    return stats


def sortKeyFunc(stat, descending):
    def key(resultSet):
        value = resultSet.stats.get(stat.key)
        if value is None:
            # Sets without the stat go last
            return (1, 0)
        return (0, -value if descending else value)
    return key


def countCombinations(groups):
    total = 1
    for positions, pool in groups:
        total *= math.comb(len(pool), len(positions))
    return total


def pruneGroups(groups, sortStat, descending, limit=COMBINATION_LIMIT):
    """
    Keep only the best candidates of every group (by the sort stat on their own) so the number of sets stays
    manageable. Returns (groups, pruned flag).
    """
    if countCombinations(groups) <= limit:
        return groups, False

    def candKey(evaluated):
        value = evaluated.value(sortStat)
        if value is None:
            return (1, 0)
        return (0, -value if descending else value)

    ordered = [(positions, sorted(pool, key=candKey)) for positions, pool in groups]
    keep = max(len(pool) for _, pool in ordered)
    while keep > 1:
        trial = [(positions, pool[:max(keep, len(positions))]) for positions, pool in ordered]
        if countCombinations(trial) <= limit:
            return trial, True
        keep = int(keep * 0.9)
    return [(positions, pool[:len(positions)]) for positions, pool in ordered], True


def rankSets(groups, constraints, sortStat, descending, count, baseFitStats, fitStatKeys, isCancelled=None):
    """
    groups: [(positions, [Evaluated])], one per abyssal type. Returns best `count` estimated sets.
    Pure Python, safe to run outside of the GUI thread.
    """
    def generate():
        perGroup = [itertools.combinations(pool, len(positions)) for positions, pool in groups]
        positions = tuple(p for group in groups for p in group[0])
        for n, selection in enumerate(itertools.product(*perGroup)):
            if isCancelled is not None and n % 2000 == 0 and isCancelled():
                return
            members = tuple(itertools.chain.from_iterable(selection))
            stats = combineStats(members, baseFitStats, fitStatKeys)
            if passesTotal(stats, constraints):
                yield ResultSet(members=members, positions=positions, stats=stats, exact=False)

    return heapq.nsmallest(count, generate(), key=sortKeyFunc(sortStat, descending))
