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
Throwaway fit copies for "what if" calculations (heat simulator, abyssal module search).

Fit.__deepcopy__ cannot be used for that: it adds the copy to the database session. The copies made here
never touch the session; references to persistent objects (character, damage pattern...) are set without
firing backrefs, so e.g. the character's fit list does not learn about them either.

Limitation: command fits and projected fits are not carried over, as both are keyed by fit ID in the
database. Generic command links are.
"""

from copy import deepcopy

from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import NoInspectionAvailable
from sqlalchemy.orm.attributes import set_committed_value

import eos.db  # noqa: F401 - sets up mappers, importing saveddata classes first is a circular import
from eos.saveddata.commandLink import CommandLink
from eos.saveddata.fit import Fit


def makeTransientCopy(fit):
    """Copy fit; module list keeps empty slots so indices match the original fit."""
    copy = Fit()
    set_committed_value(copy, '_Fit__character', fit._Fit__character)
    copy.ship = deepcopy(fit.ship)
    copy.mode = deepcopy(fit.mode)
    copy.name = fit.name
    copy.damagePattern = fit.damagePattern
    copy.targetProfile = fit.targetProfile
    copy.implantLocation = fit.implantLocation
    copy.systemSecurity = fit.systemSecurity
    copy.pilotSecurity = fit.pilotSecurity
    copy.ignoreRestrictions = fit.ignoreRestrictions
    for mod in fit.modules:
        modCopy = deepcopy(mod)
        copy.modules.appendIgnoreEmpty(modCopy)
        setOwner(copy, modCopy)
    for name in (
        'drones', 'fighters', 'implants', 'boosters',
        'projectedModules', 'projectedDrones', 'projectedFighters'
    ):
        target = getattr(copy, name)
        for thing in getattr(fit, name):
            thingCopy = deepcopy(thing)
            target.append(thingCopy)
            setOwner(copy, thingCopy)
    for link in fit.commandLinks:
        copy.commandLinks.append(CommandLink(link.linkType, link.strength, link.mindlink, link.active))
    return copy


def setOwner(fit, thing):
    """
    Items find their fit via .owner, which SQLAlchemy fills from the fit ID column for saved fits. Items of a
    transient fit have no such ID, so it has to be set by hand (eg. modules need it for cycle parameters).
    Only plain many-to-one owners are set: implants' owner is a collection (backref of the fit's implant
    list), filled in when they are appended.
    """
    try:
        mapper = sa_inspect(type(thing))
    except NoInspectionAvailable:
        return
    relationship = mapper.relationships.get('owner')
    if relationship is None or relationship.uselist:
        return
    if thing.owner is not fit:
        thing.owner = fit


def recalc(fit, factorReload=None):
    if factorReload is None:
        from service.fit import Fit as FitService
        factorReload = FitService.getInstance().serviceFittingOptions['useGlobalForceReload']
    fit.factorReload = factorReload
    fit.clear()
    fit.calculateModifiedAttributes()
