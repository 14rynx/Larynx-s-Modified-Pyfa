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
Stats abyssal module sets can be filtered and sorted by.

- price: sum of contract prices;
- module stats: mutated attributes (and a few derived ones) of the modules as fitted, i.e. after skills and
  ship bonuses; a set uses the sum over its modules, like the splash bot does;
- fit stats: stats of the whole fit with the set fitted.
"""

import math
from dataclasses import dataclass

import eos.db

KIND_PRICE = 'price'
KIND_MODULE = 'module'
KIND_FIT = 'fit'


@dataclass(frozen=True)
class StatDef:
    key: str
    label: str
    unit: str
    kind: str
    highIsGood: bool
    attrName: str = None
    scale: float = 1.0

    def format(self, value):
        if value is None:
            return ''
        if isinstance(value, float) and math.isinf(value):
            return 'stable' if self.key == 'capLasts' else '∞'
        if self.kind == KIND_PRICE:
            return formatIsk(value)
        absValue = abs(value)
        if absValue >= 1000:
            text = '{:,.0f}'.format(value)
        elif absValue >= 100:
            text = '{:.1f}'.format(value)
        elif absValue >= 1:
            text = '{:.2f}'.format(value)
        else:
            text = '{:.4g}'.format(value)
        return '{} {}'.format(text, self.unit).strip()


PRICE_STAT = StatDef('price', 'Price', 'ISK', KIND_PRICE, highIsGood=False)

FIT_STATS = (
    StatDef('cpuLeft', 'CPU left', 'tf', KIND_FIT, True),
    StatDef('pgLeft', 'Powergrid left', 'MW', KIND_FIT, True),
    StatDef('ehp', 'EHP', 'EHP', KIND_FIT, True),
    StatDef('activeTank', 'Active tank', 'EHP/s', KIND_FIT, True),
    StatDef('maxSpeed', 'Max speed', 'm/s', KIND_FIT, True),
    StatDef('alignTime', 'Align time', 's', KIND_FIT, False),
    StatDef('signature', 'Signature radius', 'm', KIND_FIT, False),
    StatDef('capDelta', 'Cap balance', 'GJ/s', KIND_FIT, True),
    StatDef('capLasts', 'Cap lasts', 's', KIND_FIT, True),
    StatDef('dps', 'DPS', 'HP/s', KIND_FIT, True),
    StatDef('volley', 'Volley', 'HP', KIND_FIT, True),
)

DERIVED_STATS = (
    StatDef('repPerSec', 'Repair per second', 'HP/s', KIND_MODULE, True),
    StatDef('repPerGj', 'Repair per GJ', 'HP/GJ', KIND_MODULE, True),
    StatDef('gjPerSec', 'Cap use per second', 'GJ/s', KIND_MODULE, False),
)

REPAIR_ATTRS = ('shieldBonus', 'armorDamageAmount', 'structureDamageAmount')


def moduleStatDefs(abyssalTypeIDs):
    """Stats for mutated attributes of given abyssal types (union over all their mutaplasmids)."""
    defs = {}
    for typeID in abyssalTypeIDs:
        for mutaplasmid in mutaplasmidsForType(typeID):
            for dynAttr in mutaplasmid.attributes:
                info = eos.db.getAttributeInfo(dynAttr.attributeID)
                if info is None or info.name in defs:
                    continue
                unitName = getattr(info.unit, 'name', None) if info.unit is not None else None
                unit = getattr(info.unit, 'displayName', '') if info.unit is not None else ''
                scale = 1.0
                if unitName == 'Milliseconds':
                    scale, unit = 0.001, 's'
                defs[info.name] = StatDef(
                    key='attr:{}'.format(info.name),
                    label=info.displayName or info.name,
                    unit=unit or '',
                    kind=KIND_MODULE,
                    highIsGood=bool(info.highIsGood),
                    attrName=info.name,
                    scale=scale)
    return sorted(defs.values(), key=lambda d: d.label.lower())


_mutaplasmidCache = {}


def mutaplasmidsForType(typeID):
    if typeID not in _mutaplasmidCache:
        from eos.gamedata import DynamicItem
        session = eos.db.get_gamedata_session()
        _mutaplasmidCache[typeID] = session.query(DynamicItem).filter(DynamicItem.resultingTypeID == typeID).all()
    return _mutaplasmidCache[typeID]


def collectModuleStats(mod, statDefs):
    stats = {}
    for stat in statDefs:
        if stat.attrName is None:
            continue
        value = mod.getModifiedItemAttr(stat.attrName)
        if value is not None:
            stats[stat.key] = value * stat.scale
    cycle = (mod.rawCycleTime or 0) / 1000
    capNeed = mod.getModifiedItemAttr('capacitorNeed') or 0
    amount = next((mod.getModifiedItemAttr(a) for a in REPAIR_ATTRS if mod.getModifiedItemAttr(a)), None)
    if amount and cycle:
        stats['repPerSec'] = amount / cycle
        if capNeed:
            stats['repPerGj'] = amount / capNeed
    if capNeed and cycle:
        stats['gjPerSec'] = capNeed / cycle
    return stats


def collectFitStats(fit):
    ship = fit.ship
    stats = {
        'cpuLeft': (ship.getModifiedItemAttr('cpuOutput') or 0) - fit.cpuUsed,
        'pgLeft': (ship.getModifiedItemAttr('powerOutput') or 0) - fit.pgUsed,
        'ehp': sum(v for v in fit.ehp.values() if v),
        'maxSpeed': fit.maxSpeed,
        'alignTime': fit.alignTime,
        'signature': ship.getModifiedItemAttr('signatureRadius'),
        'dps': fit.getTotalDps().total,
        'volley': fit.getTotalVolley().total,
    }
    tank = fit.effectiveTank
    stats['activeTank'] = sum(tank.get(k) or 0 for k in ('shieldRepair', 'armorRepair', 'hullRepair'))
    fit.simulateCap()
    stats['capDelta'] = fit.capDelta
    stats['capLasts'] = math.inf if fit.capStable else (fit.capState or 0)
    return stats


def fitsResources(fitStats):
    return fitStats.get('cpuLeft', 0) >= -1e-6 and fitStats.get('pgLeft', 0) >= -1e-6


def formatIsk(value):
    if value is None or math.isinf(value):
        return ''
    for limit, suffix in ((1e12, 't'), (1e9, 'b'), (1e6, 'm'), (1e3, 'k')):
        if abs(value) >= limit:
            return '{:.2f}{}'.format(value / limit, suffix)
    return '{:.0f}'.format(value)


def parseIsk(text):
    """'1.5b', '300m', '20kk', '1,000,000' -> float; empty -> None."""
    text = (text or '').strip().lower().replace(',', '').replace(' ', '')
    if not text:
        return None
    multiplier = 1
    while text and text[-1] in 'kmbt':
        multiplier *= {'k': 1e3, 'm': 1e6, 'b': 1e9, 't': 1e12}[text[-1]]
        text = text[:-1]
    return float(text) * multiplier

