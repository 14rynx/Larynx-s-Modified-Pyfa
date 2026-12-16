import math
import os
import sys

script_dir = os.path.dirname(os.path.abspath(__file__))
sys.path.append(os.path.realpath(os.path.join(script_dir, '..', '..', '..')))

import pytest  # noqa: E402

from service.heatSim import (  # noqa: E402
    Cycle, DiscreteChance, RackParams, SimModule, SimResult, buildDefaultCycles, moveCycle, simulate,
    toggleCycle)


def test_discreteChance_add_caps_and_sums_to_one():
    dist = DiscreteChance(maxLevel=10)
    for _ in range(5):
        dist.add(0.5, 3)
    assert math.isclose(sum(dist.points.values()), 1)
    assert max(dist.points) == 10
    # 4+ hits out of 5 reach the cap: (5 + 1) / 32
    assert math.isclose(dist.chanceOver(10), 6 / 32)
    assert math.isclose(dist.chanceAt(0), 1 / 32)


def test_discreteChance_zero_chance_keeps_no_points():
    dist = DiscreteChance(maxLevel=40)
    dist.add(0, 5)
    assert dist.points == {0: 1.0}
    assert dist.maxPossible() == 0


def test_discretize_keeps_expected_value():
    dist = DiscreteChance(maxLevel=1, points={0.12345: 0.3, 0.6789: 0.7})
    expected = dist.expected()
    dist.discretize(2)
    assert all(round(level, 2) == level for level in dist.points)
    assert math.isclose(dist.expected(), expected)
    assert math.isclose(sum(dist.points.values()), 1)


def _module(heatGeneration=0.04, heatDamage=5.0, cycles=()):
    return SimModule(
        name='m', present=True, heatGeneration=heatGeneration, heatDamage=heatDamage, hp=40,
        coldCycleTime=5, hotCycleTime=5, canOverheat=True, cycles=list(cycles))


def test_rack_heat_follows_closed_form():
    # One module overheated for the whole time, it can never burn (no damage), so influx is constant
    module = _module(heatGeneration=0.02, heatDamage=0, cycles=[Cycle(0, 1000, True)])
    rack = RackParams(attenuation=0.5, heatGenerationMultiplier=0.5, dissipationRate=0.01)
    heats = [state.heat.expected() for state in simulate(rack, [module], 50)]
    u = 0.02 * 0.5
    h = 0
    for tick, heat in enumerate(heats):
        if tick > 0:  # influx counts the cycle running during the previous second
            h = math.exp(-0.01) * h + (1 - math.exp(-0.01)) / 0.01 * u
        assert math.isclose(heat, h, rel_tol=1e-9, abs_tol=1e-12)


def test_damage_roll_uses_expected_heat_and_modifiers():
    module = _module(heatDamage=5, cycles=[Cycle(0, 5, True)])
    neighbour = SimModule(name='n', present=True, hp=40)
    rack = RackParams(
        startHeat=0.5, attenuation=0.5, shipChanceModifier=0.8, filledChanceModifier=0.75,
        heatGenerationMultiplier=1, dissipationRate=0.01)
    # Yielded distributions are live objects, snapshot them
    states = [(s.heat.expected(), [d.copy() for d in s.damage]) for s in simulate(rack, [module, neighbour], 6)]
    # Cycle ends at t=5, so damage is only rolled on that tick
    assert states[4][1][0].chanceAt(0) == 1
    heat, damage = states[5]
    selfChance = heat * 0.8 * 0.75
    assert math.isclose(damage[0].chanceAt(5), selfChance)
    assert math.isclose(damage[1].chanceAt(5), selfChance * 0.5)


def test_empty_positions_count_for_distance_only():
    module = _module(cycles=[Cycle(0, 5, True)])
    empty = SimModule(present=False)
    target = SimModule(name='t', present=True, hp=40)
    rack = RackParams(startHeat=1, attenuation=0.5)
    state = list(simulate(rack, [module, empty, target], 6))[-1]
    assert state.damage[1] is None
    selfChance = state.damage[0].chanceOver(5)
    assert math.isclose(state.damage[2].chanceOver(5), selfChance * 0.25)


def test_burnt_module_stops_heating():
    # Huge damage: the first roll burns the module for sure at full heat, after which it adds no heat
    module = _module(heatGeneration=0.04, heatDamage=40, cycles=[Cycle(t, t + 1, True) for t in range(100)])
    rack = RackParams(startHeat=1, attenuation=0.5, dissipationRate=0.01)
    result = SimResult(rack, [module], 30)
    assert result.metrics['burnout'][0][-1] > 0.99
    assert result.heatExpected[-1] < result.heatExpected[5]


def test_buildDefaultCycles_hot_then_cold_with_reload():
    module = _module()
    module.hotCycleTime = 2
    module.coldCycleTime = 3
    module.shotsBeforeReload = 3
    module.reloadTime = 10
    cycles = buildDefaultCycles(module, overheat=True, heatUntil=5, duration=30)
    assert [(c.start, c.end, c.overheated, c.reload) for c in cycles[:6]] == [
        (0, 2, True, False), (2, 4, True, False), (4, 6, True, False), (6, 16, False, True),
        (16, 19, False, False), (19, 22, False, False)]
    assert buildDefaultCycles(module, overheat=True, heatUntil=5, duration=30, keepCycling=False)[-1].end == 16
    assert not any(c.reload for c in buildDefaultCycles(module, True, 5, 30, withReloads=False))


def test_reload_blocks_cycles_and_moves_along():
    module = _module()
    module.coldCycleTime = 4
    module.hotCycleTime = 3
    module.reloadTime = 10
    module.cycles = [Cycle(0, 4, False), Cycle(4, 14, False, reload=True), Cycle(14, 18, False)]
    assert not toggleCycle(module, 1)
    # Next cycle can not start inside the reload
    moveCycle(module, 2, 9)
    assert module.cycles[2].start == 14
    # Shortening the cycle before the reload pulls reload and following cycle along
    toggleCycle(module, 0)
    assert [(c.start, c.end, c.reload) for c in module.cycles] == [(0, 3, False), (3, 13, True), (13, 17, False)]
    # Reloads neither heat nor roll damage
    assert not module.heatedAt(5) and not module.endingHeatedCycleAt(13)


def test_reload_ends_on_full_second():
    # Module is activated again by hand after reloading, which happens on a server tick
    module = _module()
    module.hotCycleTime = 2.55
    module.coldCycleTime = 3
    module.shotsBeforeReload = 3
    module.reloadTime = 60
    cycles = buildDefaultCycles(module, overheat=True, heatUntil=200, duration=150)
    reloads = [(c.start, c.end) for c in cycles if c.reload]
    assert math.isclose(reloads[0][0], 7.65) and reloads[0][1] == 68
    assert cycles[4].start == 68
    assert all(end == int(end) for _, end in reloads)


def test_reload_end_is_snapped_again_after_edits():
    module = _module()
    module.coldCycleTime = 4
    module.hotCycleTime = 2.5
    module.reloadTime = 10
    module.cycles = [Cycle(0, 4, False), Cycle(4, 14, False, reload=True), Cycle(14, 18, False)]
    # Cycle gets 1.5 s shorter: reload starts earlier, but still only ends on a full second
    toggleCycle(module, 0)
    assert [(c.start, c.end) for c in module.cycles] == [(0, 2.5), (2.5, 13), (13, 17)]
    toggleCycle(module, 0)
    assert [(c.start, c.end) for c in module.cycles] == [(0, 4), (4, 14), (14, 18)]
    # Dragging the first cycle by 0.5 s pushes the reload over the next full second
    module.cycles[0] = Cycle(0.5, 4.5, False)
    module.cycles[1] = Cycle(4.5, 15, False, reload=True)
    module.cycles[2] = Cycle(15, 19, False)
    moveCycle(module, 0, 1)
    assert [(c.start, c.end) for c in module.cycles] == [(1, 5), (5, 15), (15, 19)]


def test_toggleCycle_pulls_and_pushes_chained_cycles():
    module = _module()
    module.coldCycleTime = 4
    module.hotCycleTime = 3
    module.cycles = [Cycle(0, 4, False), Cycle(4, 8, False), Cycle(10, 14, False)]
    toggleCycle(module, 0)  # becomes hot: 1 s shorter, pulls the chained cycle, gap stops it
    assert [(c.start, c.end, c.overheated) for c in module.cycles] == [
        (0, 3, True), (3, 7, False), (10, 14, False)]
    toggleCycle(module, 0)  # back to cold: pushes again, gap absorbs the rest
    assert [(c.start, c.end) for c in module.cycles] == [(0, 4), (4, 8), (10, 14)]


def test_moveCycle_snaps_and_never_overlaps():
    module = _module()
    module.cycles = [Cycle(0, 2.5, True), Cycle(2.5, 5, True), Cycle(5, 7.5, True)]
    moveCycle(module, 1, 3.4)  # nearest whole second
    assert (module.cycles[1].start, module.cycles[2].start) == (3, 5.5)
    moveCycle(module, 1, 2.7)  # closer to end of previous cycle than to 3
    assert module.cycles[1].start == 2.5
    moveCycle(module, 1, -5)
    assert module.cycles[1].start == 2.5


@pytest.mark.parametrize('dissipation', [0.01, 0.02])
def test_sim_probabilities_stay_valid(dissipation):
    modules = [
        _module(heatGeneration=0.04, heatDamage=7.2, cycles=[Cycle(t * 7.5, t * 7.5 + 7.5, True) for t in range(20)]),
        _module(heatGeneration=0.02, heatDamage=3.75, cycles=[Cycle(t * 5, t * 5 + 5, True) for t in range(30)]),
        SimModule(name='p', present=True, hp=40)]
    rack = RackParams(attenuation=0.5, filledChanceModifier=0.8, dissipationRate=dissipation)
    for state in simulate(rack, modules, 150):
        assert math.isclose(sum(state.heat.points.values()), 1, abs_tol=1e-9)
        assert 0 <= state.heat.expected() <= 1 + 1e-12
        for dist in state.damage:
            assert math.isclose(sum(dist.points.values()), 1, abs_tol=1e-9)
