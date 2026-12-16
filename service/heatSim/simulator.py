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
Tick accurate (1 server tick = 1 second) overheat simulator, ported from 14rynx/heat_simulator.

Instead of rolling dice, the simulator tracks full probability distributions:
- rack heat (0..1) as a distribution, since burnt modules stop generating heat;
- accumulated heat damage per module (0..hp), to know burnout chances.

Each tick:
1. Heat influx: every module which was in an overheated cycle during the previous tick and is not burnt
   adds heatAbsorbtionRateModifier * ship heatGenerationMultiplier per second.
2. Rack heat follows h' = u - d * h (d = dissipation rate, 1% per second), solved over one second:
   h(t + 1) = e^-d * h(t) + (1 - e^-d) / d * u, capped at 100%.
3. Every overheated cycle ending during this tick rolls damage against every module in the rack, with
   chance = E[rack heat] * attenuation ^ distance * ship chance modifier * filled slot ratio
   and damage = heatDamage of the module whose cycle ended. Damage dealt to other modules also needs the
   source module to not be burnt.
"""

import math
from dataclasses import dataclass, field
from typing import List, Optional

from .discreteChance import DiscreteChance


# Discretization of rack heat distribution, see DiscreteChance.discretize
HEAT_DISCRETIZATION = 3
# Tolerance in seconds to consider two cycles connected (original used 0.01 px at 10 px/s)
CONNECT_EPS = 1e-3
# Float noise allowed when rounding reload ends up to the next full second
RELOAD_EPS = 1e-6


@dataclass
class RackParams:
    startHeat: float = 0.0  # 0..1
    attenuation: float = 0.25
    shipChanceModifier: float = 1.0
    filledChanceModifier: float = 1.0  # online modules / (high + mid + low + rig slots)
    heatGenerationMultiplier: float = 1.0  # ship attribute heatGenerationMultiplier
    dissipationRate: float = 0.01  # ship attribute heatDissipationRate*, per second


@dataclass
class Cycle:
    """
    One block on a module's timeline: a cycle (overheated or not), or a reload during which the module
    can not cycle. Reloads are part of the chain, so they move along when the cycles before them do.
    """
    start: float
    end: float
    overheated: bool
    reload: bool = False

    @property
    def length(self):
        return self.end - self.start


@dataclass
class SimModule:
    """One rack position. Empty positions have present=False and take part in distances only."""
    name: str = ''
    present: bool = False
    heatGeneration: float = 0.0  # heatAbsorbtionRateModifier (0.01 / 0.02 / 0.04)
    heatDamage: float = 0.0
    hp: float = 40.0
    coldCycleTime: float = 0.0  # seconds
    hotCycleTime: float = 0.0  # seconds
    canOverheat: bool = False
    # Only used to build default schedules
    shotsBeforeReload: int = 0  # 0 - never reloads
    reloadTime: float = 0.0  # seconds
    reactivationDelay: float = 0.0  # seconds
    cycles: List[Cycle] = field(default_factory=list)

    # Cycle lookups, ported 1:1 from ModuleCycles

    def heatedAt(self, tick):
        for cycle in self.cycles:
            if cycle.start <= tick < cycle.end:
                return cycle.overheated
        return False

    def endingHeatedCycleAt(self, tick):
        for cycle in self.cycles:
            if cycle.end - 1 < tick <= cycle.end:
                return cycle.overheated
        return False


def buildDefaultCycles(module, overheat, heatUntil, duration, keepCycling=True, withReloads=True):
    """
    Cycles from t=0: overheated ones while they start before heatUntil (turning overload off does not affect
    the running cycle), then cold ones until duration if module keeps cycling. With reloads, a reload block
    is inserted every time the module runs out of charges.
    """
    cycles = []
    if not module.present:
        return cycles
    canHeat = overheat and module.canOverheat and module.hotCycleTime > 0
    t = 0.0
    done = 0
    while t < duration:
        if canHeat and t < heatUntil:
            length, hot = module.hotCycleTime, True
        elif keepCycling and module.coldCycleTime > 0:
            length, hot = module.coldCycleTime, False
        else:
            break
        cycles.append(Cycle(t, t + length, hot))
        t += length
        done += 1
        if (withReloads and module.shotsBeforeReload > 0 and module.reloadTime > 0
                and done % module.shotsBeforeReload == 0):
            reloadEnd = reloadEndAt(t, module.reloadTime)
            cycles.append(Cycle(t, reloadEnd, False, reload=True))
            t = reloadEnd
        else:
            t += module.reactivationDelay
    return cycles


def toggleCycle(module, idx):
    """
    Toggle cycle between overheated and normal. Its length changes accordingly; when it gets shorter, the
    cycles chained right after it are pulled back, when it gets longer, following cycles are pushed back
    as far as needed (gaps absorb the push). Port of SimulationGUI.toggle_cycle.
    """
    cycles = module.cycles
    cycle = cycles[idx]
    if not module.canOverheat or cycle.reload:
        return False
    if cycle.overheated:
        shift = module.coldCycleTime - module.hotCycleTime
    else:
        shift = module.hotCycleTime - module.coldCycleTime
    previousEnd = cycle.end
    cycle.overheated = not cycle.overheated
    cycle.end += shift
    _propagate(cycles, idx, previousEnd, shift)
    snapReloads(module)
    return True


def _propagate(cycles, idx, previousEnd, shift):
    """
    Element idx changed its end by shift (previousEnd is where it ended before). Shorter: pull back the
    elements chained right after it; longer: push following elements back as far as needed, gaps absorb
    the push.
    """
    if shift < 0:
        for nextCycle in cycles[idx + 1:]:
            if previousEnd < nextCycle.start - CONNECT_EPS:
                break
            previousEnd = nextCycle.end
            nextCycle.start += shift
            nextCycle.end += shift
    elif shift > 0:
        for nextCycle in cycles[idx + 1:]:
            shift -= min(shift, max(nextCycle.start - previousEnd, 0))
            nextCycle.start += shift
            nextCycle.end += shift
            previousEnd = nextCycle.end


def reloadEndAt(start, reloadTime):
    """
    After reloading, the module has to be activated again, which happens on a server tick: the reload
    effectively lasts until the next full second.
    """
    return float(math.ceil(start + reloadTime - RELOAD_EPS))


def snapReloads(module):
    """
    Make every reload end on the full second after its reload time passed, moving what follows like a
    changed cycle would. Needed after edits, which move reloads by fractions of a second.
    """
    cycles = module.cycles
    for idx, block in enumerate(cycles):
        if not block.reload:
            continue
        newEnd = reloadEndAt(block.start, module.reloadTime)
        if newEnd == block.end:
            continue
        previousEnd = block.end
        block.end = newEnd
        _propagate(cycles, idx, previousEnd, newEnd - previousEnd)


def moveCycle(module, idx, desiredStart):
    """
    Move cycle (and all cycles after it) so it starts at desiredStart. It cannot start before the previous
    cycle (or reload) ends, and snaps to either a whole second or to the end of the previous cycle, whichever
    is closer. Port of SimulationGUI.drag_module.
    """
    cycles = module.cycles
    minStart = cycles[idx - 1].end if idx > 0 else 0.0
    desiredStart = max(minStart, desiredStart)
    candidates = [minStart, float(math.ceil(minStart - CONNECT_EPS)), float(round(desiredStart))]
    candidates = [c for c in candidates if c >= minStart - CONNECT_EPS]
    newStart = min(candidates, key=lambda c: (abs(c - desiredStart), c))
    shift = newStart - cycles[idx].start
    if shift == 0:
        return False
    for cycle in cycles[idx:]:
        cycle.start += shift
        cycle.end += shift
    snapReloads(module)
    return True


@dataclass
class TickState:
    tick: int
    heat: DiscreteChance
    damage: List[Optional[DiscreteChance]]


def simulate(rack, modules, ticks, discretization=HEAT_DISCRETIZATION):
    """
    Generator yielding TickState for ticks 0..ticks-1. Distributions in yielded state are live objects which
    are modified/replaced on following ticks, copy them if needed.
    """
    heat = DiscreteChance(maxLevel=1)
    heat.add(1, rack.startHeat)
    damage = [DiscreteChance(maxLevel=m.hp) if m.present else None for m in modules]

    decay = math.exp(-rack.dissipationRate)
    if rack.dissipationRate > 0:
        influxScale = (1 - decay) / rack.dissipationRate
    else:
        influxScale = 1.0

    # Cycle lookups are needed many times, precompute them per tick
    heatedAt = []
    endingHeatedAt = []
    for module in modules:
        heatedAt.append([module.present and module.heatedAt(t - 1) for t in range(ticks)])
        endingHeatedAt.append([module.present and module.endingHeatedCycleAt(t) for t in range(ticks)])

    positionMods = [rack.attenuation ** d for d in range(len(modules))]

    for tick in range(ticks):
        # Heat influx, only by modules which are still alive
        influx = DiscreteChance(maxLevel=1)
        for pos, module in enumerate(modules):
            if heatedAt[pos][tick]:
                aliveChance = damage[pos].chanceUnder(module.hp)
                influx.add(aliveChance, module.heatGeneration * rack.heatGenerationMultiplier)

        # Dissipation combined with influx (exact solution of h' = u - d * h over one tick)
        heat = heat.scaled(decay).convolved(influx.scaled(influxScale))
        if len(heat) > 10 ** discretization:
            heat.discretize(discretization)

        # Damage from cycles which ended this tick
        expectedHeat = heat.expected()
        for srcPos, source in enumerate(modules):
            if not endingHeatedAt[srcPos][tick]:
                continue
            for tgtPos, tgtDamage in enumerate(damage):
                if tgtDamage is None:
                    continue
                chance = (expectedHeat * positionMods[abs(srcPos - tgtPos)]
                          * rack.shipChanceModifier * rack.filledChanceModifier)
                if srcPos != tgtPos:
                    # Module can only damage others if it is not burnt itself
                    chance *= damage[srcPos].chanceUnder(source.hp)
                tgtDamage.add(chance, source.heatDamage)

        yield TickState(tick=tick, heat=heat, damage=damage)


# Result metrics, matching "Simulation Results" display options of the original
METRIC_EXPECTED = 'expected'
METRIC_MAX = 'max'
METRIC_BURNOUT = 'burnout'
METRIC_NO_DAMAGE = 'noDamage'
METRICS = (METRIC_EXPECTED, METRIC_MAX, METRIC_BURNOUT, METRIC_NO_DAMAGE)


def _metric(dist, hp, metric):
    if metric == METRIC_EXPECTED:
        return dist.expected() / hp
    if metric == METRIC_MAX:
        return dist.maxPossible() / hp
    if metric == METRIC_BURNOUT:
        return dist.chanceOver(hp)
    if metric == METRIC_NO_DAMAGE:
        return dist.chanceAt(0)
    raise ValueError(metric)


class SimResult:
    """
    Runs the simulation and keeps everything needed to display it: per tick metrics for every module,
    expected rack heat, and snapshots of every distribution (for the details view).
    """

    def __init__(self, rack, modules, ticks):
        self.rack = rack
        self.modules = modules
        self.ticks = ticks
        self.heatExpected = []
        self.metrics = {m: [[] for _ in modules] for m in METRICS}
        self.heatSnapshots = []
        self.damageSnapshots = [[] for _ in modules]
        for state in simulate(rack, modules, ticks):
            self.heatExpected.append(state.heat.expected())
            self.heatSnapshots.append(state.heat.sortedPoints())
            for pos, (module, dist) in enumerate(zip(modules, state.damage)):
                if dist is None:
                    for m in METRICS:
                        self.metrics[m][pos].append(None)
                    self.damageSnapshots[pos].append(None)
                    continue
                for m in METRICS:
                    self.metrics[m][pos].append(_metric(dist, module.hp, m))
                self.damageSnapshots[pos].append(dist.sortedPoints())

    def firstTickReaching(self, pos, metric, threshold):
        for tick, value in enumerate(self.metrics[metric][pos]):
            if value is not None and value >= threshold:
                return tick
        return None
