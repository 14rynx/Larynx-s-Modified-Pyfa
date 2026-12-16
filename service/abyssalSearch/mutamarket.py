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

"""Abyssal modules on public item exchange contracts, as listed by mutamarket.com."""

import threading
import time
from dataclasses import dataclass, field
from typing import Dict, Optional

from logbook import Logger

from service.network import Network

pyfalog = Logger(__name__)

API_URL = 'https://mutamarket.com/api/modules/type/{typeID}/item-exchange/contracts-only/'
MODULE_URL = 'https://mutamarket.com/modules/{moduleID}'
# Solar system in contract links does not matter much, EVE opens the contract wherever it is
CONTRACT_LINK = '<url=contract:30000142//{contractID}>Contract {contractID}</url>'

REGIONS = (
    (10000002, 'The Forge'),
    (10000043, 'Domain'),
    (10000032, 'Sinq Laison'),
    (10000042, 'Metropolis'),
    (10000030, 'Heimatar'),
    (None, 'All regions'))

CACHE_TIME = 10 * 60
MAX_PAGES = 50
TIMEOUT = 30

_cache = {}
_cacheLock = threading.Lock()


@dataclass
class Candidate:
    moduleID: int
    typeID: int  # abyssal type
    sourceTypeID: int  # base item
    mutaplasmidID: int
    mutations: Dict[int, float] = field(default_factory=dict)  # attribute ID -> absolute value
    price: float = float('inf')
    contractID: Optional[int] = None
    estimatedValue: Optional[float] = None
    sourceTypeName: str = ''
    mutaplasmidName: str = ''

    @property
    def url(self):
        return MODULE_URL.format(moduleID=self.moduleID)

    @property
    def contractLink(self):
        return CONTRACT_LINK.format(contractID=self.contractID)


def parseCandidate(data):
    """Returns (candidate, skipReason). Candidates are only usable when they can simply be bought for ISK."""
    contract = data.get('contract') or {}
    if contract.get('type') != 'item_exchange':
        return None, 'not item exchange'
    if contract.get('asking_for_items', True) or contract.get('plex_count', 0):
        return None, 'asks for items'
    if (contract.get('abyssal_modules_count') or 0) + (contract.get('non_abyssal_modules_count') or 0) > 1:
        return None, 'bundle'
    price = contract.get('price')
    if price is None:
        return None, 'no price'
    try:
        mutations = {
            int(a['id']): float(a['value']) for a in data.get('mutated_attributes') or ()
            if not a.get('is_derived') and not a.get('is_virtual')}
        candidate = Candidate(
            moduleID=int(data['id']),
            typeID=int(data['type']['id']),
            sourceTypeID=int(data['source_type']['id']),
            mutaplasmidID=int(data['mutaplasmid']['id']),
            mutations=mutations,
            price=float(price),
            contractID=contract.get('id'),
            estimatedValue=data.get('estimated_value'),
            sourceTypeName=data['source_type'].get('name', ''),
            mutaplasmidName=data['mutaplasmid'].get('name', ''))
    except (KeyError, TypeError, ValueError):
        return None, 'malformed'
    return candidate, None


def fetchCandidates(typeID, regionID=None, forceRefresh=False, isCancelled=None):
    """
    Returns (candidates, skipped) for one abyssal module type. Blocking network calls; meant to run outside
    of the GUI thread. Results are cached for a while.
    """
    key = (typeID, regionID)
    now = time.time()
    with _cacheLock:
        cached = _cache.get(key)
        if cached is not None and not forceRefresh and now - cached[0] < CACHE_TIME:
            return cached[1], cached[2]

    params = {}
    if regionID is not None:
        params['region_id'] = regionID
    url = API_URL.format(typeID=typeID)
    network = Network.getInstance()
    rawItems = []
    for _ in range(MAX_PAGES):
        if isCancelled is not None and isCancelled():
            return [], {}
        page = network.get(url, type=network.PRICES, params=params, timeout=TIMEOUT).json()
        # Older API versions returned a plain list without pagination
        if isinstance(page, list):
            rawItems.extend(page)
            break
        rawItems.extend(page.get('data') or ())
        cursor = (page.get('meta') or {}).get('next_cursor')
        if not cursor:
            break
        params = dict(params, cursor=cursor)
    else:
        pyfalog.warning('Stopped fetching mutamarket type {} after {} pages', typeID, MAX_PAGES)

    candidates = []
    skipped = {}
    for data in rawItems:
        candidate, reason = parseCandidate(data)
        if candidate is None:
            skipped[reason] = skipped.get(reason, 0) + 1
        else:
            candidates.append(candidate)
    with _cacheLock:
        _cache[key] = (now, candidates, skipped)
    return candidates, skipped
