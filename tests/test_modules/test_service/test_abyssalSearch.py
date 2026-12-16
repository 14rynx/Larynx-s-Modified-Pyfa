import math
import os
import sys

script_dir = os.path.dirname(os.path.abspath(__file__))
repo_dir = os.path.realpath(os.path.join(script_dir, '..', '..', '..'))
sys.path.append(repo_dir)

import pytest  # noqa: E402

if not os.path.exists(os.path.join(repo_dir, 'eve.db')):
    pytest.skip('eve.db is needed (run db_update.py)', allow_module_level=True)

sys._called_from_test = True

from service.abyssalSearch import (  # noqa: E402
    FIT_STATS, PRICE_STAT, SCOPE_EACH, Candidate, Constraint, Evaluated, StatDef, countCombinations, parseIsk,
    formatIsk, passesEach, pruneGroups, rankSets)
from service.abyssalSearch.mutamarket import parseCandidate  # noqa: E402
from service.abyssalSearch.search import combineStats  # noqa: E402

CPU = StatDef('attr:cpu', 'CPU usage', 'tf', 'module', False, attrName='cpu')
BOOST = StatDef('attr:shieldBonus', 'Shield Bonus', 'HP', 'module', True, attrName='shieldBonus')
CPU_LEFT = next(s for s in FIT_STATS if s.key == 'cpuLeft')
FIT_KEYS = [s.key for s in FIT_STATS]


def _evaluated(n, price, cpu, boost, cpuLeft):
    return Evaluated(
        candidate=Candidate(moduleID=n, typeID=1, sourceTypeID=2, mutaplasmidID=3, price=price),
        moduleStats={CPU.key: cpu, BOOST.key: boost},
        fitStats={'cpuLeft': cpuLeft})


def test_parseIsk():
    assert parseIsk('1.5b') == 1.5e9
    assert parseIsk('300m') == 300e6
    assert parseIsk('20kk') == 20e6
    assert parseIsk('1,000') == 1000
    assert parseIsk(' ') is None
    with pytest.raises(ValueError):
        parseIsk('abc')
    assert formatIsk(2.5e9) == '2.50b'


def test_parseCandidate_filters_unbuyable_contracts():
    base = {
        'id': 1, 'type': {'id': 47785}, 'source_type': {'id': 19191, 'name': 'Pithum'},
        'mutaplasmid': {'id': 47783, 'name': 'Unstable Medium Shield Booster Mutaplasmid'},
        'mutated_attributes': [
            {'id': 50, 'value': 50.0}, {'id': 5000000, 'value': 1.0, 'is_derived': True}],
        'contract': {
            'id': 9, 'type': 'item_exchange', 'price': 1e9, 'asking_for_items': False, 'plex_count': 0,
            'abyssal_modules_count': 1, 'non_abyssal_modules_count': 0}}
    candidate, reason = parseCandidate(base)
    assert reason is None and candidate.mutations == {50: 50.0} and candidate.price == 1e9
    for patch, expected in (
        ({'type': 'auction'}, 'not item exchange'),
        ({'asking_for_items': True}, 'asks for items'),
        ({'non_abyssal_modules_count': 2}, 'bundle'),
    ):
        data = dict(base, contract=dict(base['contract'], **patch))
        assert parseCandidate(data) == (None, expected)


def test_combineStats_sums_modules_and_adds_fit_deltas():
    a = _evaluated(1, 1e9, 50, 300, cpuLeft=90)
    b = _evaluated(2, 2e9, 40, 280, cpuLeft=110)
    stats = combineStats((a, b), {'cpuLeft': 100}, ['cpuLeft'])
    assert stats['price'] == 3e9
    assert stats[CPU.key] == 90
    assert stats['cpuLeft'] == 100 + (90 - 100) + (110 - 100)


def test_rankSets_respects_constraints_and_order():
    pool = [_evaluated(i, (i + 1) * 1e8, 40 + i, 250 + 5 * i, cpuLeft=105 - i) for i in range(10)]
    groups = [((5, 6), pool)]
    constraints = [Constraint(PRICE_STAT, maximum=1e9), Constraint(CPU_LEFT, minimum=90)]
    best = rankSets(groups, constraints, BOOST, True, 3, {'cpuLeft': 100}, FIT_KEYS)
    assert len(best) == 3
    for resultSet in best:
        assert resultSet.price <= 1e9
        assert resultSet.stats['cpuLeft'] >= 90
        assert len({m.candidate.moduleID for m in resultSet.members}) == 2
    boosts = [r.stats[BOOST.key] for r in best]
    assert boosts == sorted(boosts, reverse=True)


def test_each_module_constraint():
    evaluated = _evaluated(1, 1e9, 55, 300, cpuLeft=100)
    assert passesEach(evaluated, [Constraint(CPU, maximum=60, scope=SCOPE_EACH)])
    assert not passesEach(evaluated, [Constraint(CPU, maximum=50, scope=SCOPE_EACH)])
    # Total constraints are not checked per module
    assert passesEach(evaluated, [Constraint(CPU, maximum=50)])


def test_pruneGroups_limits_combinations():
    pool = [_evaluated(i, 1e8, 40, i, cpuLeft=100) for i in range(200)]
    groups = [((1, 2, 3), pool)]
    assert countCombinations(groups) > 1000
    pruned, flag = pruneGroups(groups, BOOST, True, limit=1000)
    assert flag and countCombinations(pruned) <= 1000
    # Best candidates by the sort stat are kept
    assert max(e.moduleStats[BOOST.key] for e in pruned[0][1]) == 199
    assert math.comb(len(pruned[0][1]), 3) <= 1000


def test_transient_copy_with_implants_boosters_drones():
    """Regression: implants' owner is a collection, copying a fit with implants used to raise."""
    import eos.db
    from eos.const import FittingModuleState, ImplantLocation
    from eos.saveddata.booster import Booster
    from eos.saveddata.character import Character
    from eos.saveddata.drone import Drone
    from eos.saveddata.fit import Fit
    from eos.saveddata.implant import Implant
    from eos.saveddata.module import Module
    from eos.saveddata.ship import Ship
    from eos.const import FittingSlot
    from service.heatSim.fitRack import extractRack
    from service.transientFit import makeTransientCopy, recalc

    fit = Fit(Ship(eos.db.getItem('Vexor')), 'regression')
    fit.character = Character.getAll5()
    fit.implantLocation = ImplantLocation.FIT
    for name in ('Medium Armor Repairer II', '10MN Afterburner II', 'Heavy Neutron Blaster II'):
        mod = Module(eos.db.getItem(name))
        mod.state = FittingModuleState.OVERHEATED
        fit.modules.append(mod)
    fit.implants.append(Implant(eos.db.getItem("Inherent Implants 'Squire' Capacitor Management EM-802")))
    fit.boosters.append(Booster(eos.db.getItem('Strong Blue Pill Booster')))
    drone = Drone(eos.db.getItem('Hammerhead II'))
    drone.amount = 5
    fit.drones.append(drone)
    recalc(fit, factorReload=False)

    copy = makeTransientCopy(fit)
    recalc(copy, factorReload=False)
    assert len(copy.implants) == 1 and len(copy.boosters) == 1 and len(copy.drones) == 1
    assert all(m.owner is copy for m in copy.modules if not m.isEmpty)
    assert copy.boosters[0].owner is copy
    assert fit.implants[0] not in copy.implants
    assert math.isclose(copy.ship.getModifiedItemAttr('capacitorCapacity'),
                        fit.ship.getModifiedItemAttr('capacitorCapacity'))
    rack = extractRack(fit, FittingSlot.LOW, factorReload=False)
    assert [m.name for m in rack.modules if m.present] == ['Medium Armor Repairer II']
