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
Window searching mutamarket contracts for abyssal modules to replace modules of the active fit with.
Opened via right click on fitted modules; with several modules selected it looks for the best set.
"""

import math
import threading
import time
import traceback
from collections import OrderedDict

# noinspection PyPackageRequirements
import wx
from logbook import Logger

import eos.db
import gui.fitCommands as cmd
import gui.globalEvents as GE
import gui.mainFrame
from eos.const import FittingSlot
from gui.auxWindow import AuxiliaryFrame
from gui.utils.clipboard import toClipboard
from service.abyssalSearch import (
    DERIVED_STATS, FIT_STATS, KIND_FIT, KIND_MODULE, KIND_PRICE, PRICE_STAT, REGIONS, SCOPE_EACH, SCOPE_TOTAL,
    VERIFY_FACTOR, Constraint, FitEvaluator, ResultSet, abyssalTypeFor, countCombinations, exactStats,
    fetchCandidates, formatIsk, moduleStatDefs, parseIsk, passesEach, passesTotal, pruneGroups, rankSets,
    sortKeyFunc)
from service.fit import Fit

pyfalog = Logger(__name__)
_t = wx.GetTranslation

SLOT_NAMES = {FittingSlot.HIGH: 'High', FittingSlot.MED: 'Mid', FittingSlot.LOW: 'Low', FittingSlot.RIG: 'Rig'}
# Seconds of evaluation work per GUI event loop iteration
STEP_BUDGET = 0.06
KIND_PREFIX = {KIND_PRICE: '', KIND_MODULE: 'Module: ', KIND_FIT: 'Fit: '}


def statLabel(stat):
    return '{}{}'.format(KIND_PREFIX[stat.kind], _statShortLabel(stat))


class FilterRow:

    def __init__(self, frame, stats, stat=None):
        self.frame = frame
        self.stats = stats
        panel = frame.filtersPanel
        self.statChoice = wx.Choice(panel, choices=[statLabel(s) for s in stats])
        self.statChoice.SetSelection(stats.index(stat) if stat in stats else 0)
        self.scopeChoice = wx.Choice(panel, choices=[_t('set total'), _t('each module')])
        self.scopeChoice.SetSelection(0)
        self.scopeChoice.SetToolTip(_t('Fit stats always apply to the whole fit'))
        self.minCtrl = wx.TextCtrl(panel, size=(90, -1))
        self.minCtrl.SetHint(_t('min'))
        self.maxCtrl = wx.TextCtrl(panel, size=(90, -1))
        self.maxCtrl.SetHint(_t('max'))
        self.removeBtn = wx.Button(panel, label='✕', size=(28, -1))
        self.removeBtn.SetToolTip(_t('Remove filter'))
        self.removeBtn.Bind(wx.EVT_BUTTON, lambda e: frame.removeFilter(self))
        self.statChoice.Bind(wx.EVT_CHOICE, lambda e: self._updateScope())
        self.sizer = wx.BoxSizer(wx.HORIZONTAL)
        self.sizer.Add(self.statChoice, 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)
        self.sizer.Add(self.scopeChoice, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)
        self.sizer.Add(self.minCtrl, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)
        self.sizer.Add(self.maxCtrl, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)
        self.sizer.Add(self.removeBtn, 0, wx.ALIGN_CENTER_VERTICAL)
        self._updateScope()

    @property
    def stat(self):
        return self.stats[self.statChoice.GetSelection()]

    def _updateScope(self):
        self.scopeChoice.Enable(self.stat.kind != KIND_FIT)

    def constraint(self):
        """Constraint or None if both bounds are empty. Raises ValueError on unparsable input."""
        minimum = parseIsk(self.minCtrl.GetValue())
        maximum = parseIsk(self.maxCtrl.GetValue())
        if minimum is None and maximum is None:
            return None
        scope = SCOPE_EACH if self.scopeChoice.GetSelection() == 1 else SCOPE_TOTAL
        return Constraint(stat=self.stat, minimum=minimum, maximum=maximum, scope=scope)

    def destroy(self):
        for ctrl in (self.statChoice, self.scopeChoice, self.minCtrl, self.maxCtrl, self.removeBtn):
            ctrl.Destroy()


class AbyssalSearchFrame(AuxiliaryFrame):

    def __init__(self, parent, fitID, positions):
        super().__init__(parent, title=_t('Abyssal Search'), size=(1000, 760), resizeable=True)
        self.mainFrame = gui.mainFrame.MainFrame.getInstance()
        self.fitID = None
        self.positions = []
        self.groups = OrderedDict()  # abyssal type ID -> positions
        self.stats = []
        self.filterRows = []
        self.results = []
        self.baseRow = None
        self.baseFitStats = {}
        self.originalModuleStats = {}
        self.originalNames = {}
        self.search = None  # state of running search
        self.searchCounter = 0

        mainSizer = wx.BoxSizer(wx.VERTICAL)

        self.targetLabel = wx.StaticText(self, label='')
        mainSizer.Add(self.targetLabel, 0, wx.EXPAND | wx.ALL, 6)

        optionsSizer = wx.BoxSizer(wx.HORIZONTAL)
        self.regionChoice = wx.Choice(self, choices=[name for _, name in REGIONS])
        self.regionChoice.SetSelection(0)
        self.maxPriceCtrl = wx.TextCtrl(self, size=(90, -1))
        self.maxPriceCtrl.SetHint(_t('e.g. 2.5b'))
        self.mustFitCheck = wx.CheckBox(self, label=_t('Must fit (CPU / powergrid)'))
        self.mustFitCheck.SetValue(True)
        self.countCtrl = wx.SpinCtrl(self, min=1, max=500, initial=25, size=(70, -1))
        for label, ctrl in (
            (_t('Region'), self.regionChoice), (_t('Max total price'), self.maxPriceCtrl)
        ):
            optionsSizer.Add(wx.StaticText(self, label=label), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)
            optionsSizer.Add(ctrl, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 12)
        optionsSizer.Add(self.mustFitCheck, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 12)
        optionsSizer.Add(wx.StaticText(self, label=_t('Results')), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)
        optionsSizer.Add(self.countCtrl, 0, wx.ALIGN_CENTER_VERTICAL)
        mainSizer.Add(optionsSizer, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 6)

        sortSizer = wx.BoxSizer(wx.HORIZONTAL)
        self.sortChoice = wx.Choice(self)
        self.sortChoice.Bind(wx.EVT_CHOICE, self.OnSortStatChanged)
        self.orderChoice = wx.Choice(self, choices=[_t('Ascending'), _t('Descending')])
        self.orderChoice.SetSelection(0)
        sortSizer.Add(wx.StaticText(self, label=_t('Sort by')), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)
        sortSizer.Add(self.sortChoice, 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)
        sortSizer.Add(self.orderChoice, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 12)
        addFilterBtn = wx.Button(self, label=_t('Add filter'))
        addFilterBtn.Bind(wx.EVT_BUTTON, lambda e: self.addFilter())
        sortSizer.Add(addFilterBtn, 0, wx.ALIGN_CENTER_VERTICAL)
        mainSizer.Add(sortSizer, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 6)

        self.filtersPanel = wx.Panel(self)
        self.filtersSizer = wx.BoxSizer(wx.VERTICAL)
        self.filtersPanel.SetSizer(self.filtersSizer)
        mainSizer.Add(self.filtersPanel, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 6)

        actionSizer = wx.BoxSizer(wx.HORIZONTAL)
        self.searchBtn = wx.Button(self, label=_t('Search'))
        self.searchBtn.Bind(wx.EVT_BUTTON, lambda e: self.startSearch(refresh=False))
        self.refreshBtn = wx.Button(self, label=_t('Search with fresh market data'))
        self.refreshBtn.Bind(wx.EVT_BUTTON, lambda e: self.startSearch(refresh=True))
        self.cancelBtn = wx.Button(self, label=_t('Cancel'))
        self.cancelBtn.Bind(wx.EVT_BUTTON, lambda e: self.cancelSearch())
        self.cancelBtn.Disable()
        self.gauge = wx.Gauge(self, range=100, size=(160, -1))
        self.statusLabel = wx.StaticText(self, label='')
        actionSizer.Add(self.searchBtn, 0, wx.RIGHT, 4)
        actionSizer.Add(self.refreshBtn, 0, wx.RIGHT, 4)
        actionSizer.Add(self.cancelBtn, 0, wx.RIGHT, 12)
        actionSizer.Add(self.gauge, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        actionSizer.Add(self.statusLabel, 1, wx.ALIGN_CENTER_VERTICAL)
        mainSizer.Add(actionSizer, 0, wx.EXPAND | wx.ALL, 6)

        splitter = wx.SplitterWindow(self, style=wx.SP_LIVE_UPDATE | wx.SP_3D)
        self.resultList = wx.ListCtrl(splitter, style=wx.LC_REPORT | wx.LC_SINGLE_SEL)
        self.resultList.Bind(wx.EVT_LIST_ITEM_SELECTED, self.OnResultSelected)
        self.resultList.Bind(wx.EVT_LIST_ITEM_RIGHT_CLICK, self.OnResultRightClick)
        self.resultList.Bind(wx.EVT_LIST_ITEM_ACTIVATED, lambda e: self.openMutamarket())
        # Details of the selected set: its modules next to the ones they replace, and the fit before / after
        self.detailsPanel = wx.Panel(splitter)
        detailsSizer = wx.BoxSizer(wx.VERTICAL)
        self.moduleDetails = wx.ListCtrl(self.detailsPanel, style=wx.LC_REPORT | wx.LC_SINGLE_SEL)
        self.moduleDetails.Bind(wx.EVT_LIST_ITEM_RIGHT_CLICK, self.OnModuleDetailRightClick)
        self.moduleDetails.Bind(wx.EVT_LIST_ITEM_ACTIVATED, self.OnModuleDetailActivated)
        self.moduleDetails.SetToolTip(
            _t('Right click a module for its contract, double click to open it on Mutamarket'))
        self.fitDetails = wx.ListCtrl(self.detailsPanel, style=wx.LC_REPORT | wx.LC_SINGLE_SEL)
        self.fitDetails.SetMinSize((-1, 100))
        modulesLabel = wx.StaticText(self.detailsPanel, label=_t('Modules of selected set'))
        detailsSizer.Add(modulesLabel, 0, wx.TOP | wx.BOTTOM, 3)
        detailsSizer.Add(self.moduleDetails, 1, wx.EXPAND)
        detailsSizer.Add(wx.StaticText(self.detailsPanel, label=_t('Fit')), 0, wx.TOP | wx.BOTTOM, 3)
        detailsSizer.Add(self.fitDetails, 0, wx.EXPAND)
        self.detailsPanel.SetSizer(detailsSizer)
        self.detailMembers = []
        splitter.SplitHorizontally(self.resultList, self.detailsPanel, -300)
        splitter.SetMinimumPaneSize(80)
        splitter.SetSashGravity(1.0)
        mainSizer.Add(splitter, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, 6)

        buttonSizer = wx.BoxSizer(wx.HORIZONTAL)
        self.applyBtn = wx.Button(self, label=_t('Apply to fit'))
        self.applyBtn.Bind(wx.EVT_BUTTON, lambda e: self.applySelected())
        self.mutamarketBtn = wx.Button(self, label=_t('Open on Mutamarket'))
        self.mutamarketBtn.Bind(wx.EVT_BUTTON, lambda e: self.openMutamarket())
        self.contractBtn = wx.Button(self, label=_t('Copy contract links'))
        self.contractBtn.Bind(wx.EVT_BUTTON, lambda e: self.copyContracts())
        for btn in (self.applyBtn, self.mutamarketBtn, self.contractBtn):
            buttonSizer.Add(btn, 0, wx.RIGHT, 4)
            btn.Disable()
        mainSizer.Add(buttonSizer, 0, wx.ALL, 6)

        self.SetSizer(mainSizer)
        self.Bind(wx.EVT_CLOSE, self.OnClose)
        self.Bind(wx.EVT_CHAR_HOOK, self.kbEvent)
        self.mainFrame.Bind(GE.FIT_CHANGED, self.OnFitChanged)
        self.mainFrame.Bind(GE.FIT_REMOVED, self.OnFitRemoved)

        self.setTargets(fitID, positions)

    @classmethod
    def openFor(cls, parent, fitID, positions):
        if cls._instance:
            cls._instance.setTargets(fitID, positions)
            cls._instance.Raise()
            return cls._instance
        return cls.openOne(parent, fitID, positions)

    # Targets

    def getFit(self):
        return Fit.getInstance().getFit(self.fitID) if self.fitID is not None else None

    def setTargets(self, fitID, positions):
        self.cancelSearch()
        fit = Fit.getInstance().getFit(fitID)
        self.fitID = fitID
        self.positions = list(positions)
        self.groups = OrderedDict()
        for position in self.positions:
            typeID = abyssalTypeFor(fit.modules[position])
            if typeID is not None:
                self.groups.setdefault(typeID, []).append(position)
        self.SetTitle('{} - {}'.format(_t('Abyssal Search'), fit.name))
        self._updateTargetLabel(fit)
        self._setStats(moduleStatDefs(list(self.groups)))
        self.clearResults()
        self.statusLabel.SetLabel('')
        self.Layout()

    def _updateTargetLabel(self, fit):
        lines = []
        for typeID, groupPositions in self.groups.items():
            item = eos.db.getItem(typeID)
            names = ', '.join('{} ({})'.format(
                _moduleName(fit.modules[p]), slotLabel(fit, p)) for p in groupPositions)
            lines.append('{}  →  {} x {}'.format(names, len(groupPositions), item.name if item else typeID))
        self.targetLabel.SetLabel('\n'.join(lines))

    def targetsValid(self, fit=None):
        """
        Searched slots still hold modules which can be replaced by the same abyssal types (whatever exactly is
        fitted there now, e.g. after applying a result or undoing it).
        """
        fit = fit or self.getFit()
        if fit is None:
            return False
        for typeID, groupPositions in self.groups.items():
            for position in groupPositions:
                if position >= len(fit.modules) or abyssalTypeFor(fit.modules[position]) != typeID:
                    return False
        return True

    def _setStats(self, moduleStats):
        previousSort = self.sortStat() if self.stats else None
        previousFilters = [(row.stat, row.minCtrl.GetValue(), row.maxCtrl.GetValue(), row.scopeChoice.GetSelection())
                           for row in self.filterRows]
        self.stats = [PRICE_STAT, *moduleStats, *DERIVED_STATS, *FIT_STATS]
        self.sortChoice.SetItems([statLabel(s) for s in self.stats])
        self.sortChoice.SetSelection(self._statIndex(previousSort, default=0))
        for row in list(self.filterRows):
            self.removeFilter(row, layout=False)
        for stat, minText, maxText, scope in previousFilters:
            if stat.key in {s.key for s in self.stats}:
                row = self.addFilter(stat=self.stats[self._statIndex(stat)], layout=False)
                row.minCtrl.SetValue(minText)
                row.maxCtrl.SetValue(maxText)
                row.scopeChoice.SetSelection(scope)
        self._relayoutFilters()

    def _statIndex(self, stat, default=0):
        if stat is None:
            return default
        for i, s in enumerate(self.stats):
            if s.key == stat.key:
                return i
        return default

    def sortStat(self):
        return self.stats[self.sortChoice.GetSelection()]

    def addFilter(self, stat=None, layout=True):
        row = FilterRow(self, self.stats, stat=stat)
        self.filterRows.append(row)
        self.filtersSizer.Add(row.sizer, 0, wx.EXPAND | wx.BOTTOM, 3)
        if layout:
            self._relayoutFilters()
        return row

    def removeFilter(self, row, layout=True):
        self.filtersSizer.Detach(row.sizer)
        row.destroy()
        self.filterRows.remove(row)
        if layout:
            self._relayoutFilters()

    def _relayoutFilters(self):
        self.filtersPanel.Layout()
        self.filtersPanel.InvalidateBestSize()
        self.Layout()

    def OnSortStatChanged(self, event):
        stat = self.sortStat()
        self.orderChoice.SetSelection(1 if stat.highIsGood else 0)

    # Search

    def readSettings(self):
        constraints = []
        for row in self.filterRows:
            constraint = row.constraint()
            if constraint is not None:
                constraints.append(constraint)
        maxPrice = parseIsk(self.maxPriceCtrl.GetValue())
        if maxPrice is not None:
            constraints.append(Constraint(stat=PRICE_STAT, maximum=maxPrice, scope=SCOPE_TOTAL))
        if self.mustFitCheck.GetValue():
            for stat in FIT_STATS:
                if stat.key in ('cpuLeft', 'pgLeft'):
                    constraints.append(Constraint(stat=stat, minimum=0))
        return {
            'constraints': constraints,
            'maxPrice': maxPrice,
            'regionID': REGIONS[self.regionChoice.GetSelection()][0],
            'sortStat': self.sortStat(),
            'descending': self.orderChoice.GetSelection() == 1,
            'count': self.countCtrl.GetValue()}

    def startSearch(self, refresh):
        if not self.groups:
            return
        fit = self.getFit()
        if not self.targetsValid(fit):
            self.statusLabel.SetLabel(_t('The fit changed; right click the modules again to search for them.'))
            return
        try:
            settings = self.readSettings()
        except ValueError:
            wx.MessageBox(_t('Could not read a filter value. Use numbers, optionally with k/m/b suffix.'),
                          _t('Abyssal Search'), wx.OK | wx.ICON_WARNING, self)
            return
        self.cancelSearch()
        self.clearResults()
        self.searchCounter += 1
        searchID = self.searchCounter
        self.search = {
            'id': searchID, 'settings': settings, 'cancelled': False, 'started': time.time(),
            'candidates': {}, 'skipped': {}}
        self._setBusy(True)
        self.gauge.Pulse()
        self.statusLabel.SetLabel(_t('Fetching contracts from mutamarket...'))
        typeIDs = list(self.groups)
        regionID = settings['regionID']
        search = self.search

        def worker():
            try:
                fetched = {}
                skipped = {}
                for typeID in typeIDs:
                    candidates, skip = fetchCandidates(
                        typeID, regionID=regionID, forceRefresh=refresh, isCancelled=lambda: search['cancelled'])
                    fetched[typeID] = candidates
                    for reason, amount in skip.items():
                        skipped[reason] = skipped.get(reason, 0) + amount
                wx.CallAfter(self._onFetched, searchID, fetched, skipped, None)
            except Exception as e:
                pyfalog.warning('Mutamarket fetch failed:\n{}', traceback.format_exc())
                wx.CallAfter(self._onFetched, searchID, None, None, e)

        threading.Thread(target=worker, name='AbyssalFetch', daemon=True).start()

    def _isCurrent(self, searchID):
        return bool(self) and self.search is not None and self.search['id'] == searchID and not self.search['cancelled']

    def _onFetched(self, searchID, fetched, skipped, error):
        if not self._isCurrent(searchID):
            return
        if error is not None:
            message = getattr(error, 'message', None) or str(error) or type(error).__name__
            self._finish(_t('Could not fetch contracts: {}').format(message))
            return
        search = self.search
        search['skipped'] = skipped
        settings = search['settings']
        fit = self.getFit()
        try:
            moduleStats = [s for s in self.stats if s.kind == KIND_MODULE and s.attrName]
            search['evaluator'] = FitEvaluator(fit, moduleStats)
        except Exception as e:
            pyfalog.error('Failed to set up evaluation:\n{}', traceback.format_exc())
            self._finish('{} ({}: {})'.format(_t('Could not evaluate the fit'), type(e).__name__, e))
            return
        # Contracts too expensive on their own can be dropped before evaluation
        maxPrice = settings['maxPrice']
        queue = []
        for typeID, candidates in fetched.items():
            for candidate in candidates:
                if maxPrice is not None and candidate.price > maxPrice:
                    continue
                queue.append((typeID, candidate))
        search['queue'] = queue
        search['evaluated'] = {typeID: [] for typeID in self.groups}
        search['total'] = len(queue)
        search['done'] = 0
        search['fetchedCount'] = sum(len(c) for c in fetched.values())
        self.gauge.SetRange(max(1, len(queue)))
        self.gauge.SetValue(0)
        self._baseRowFrom(search['evaluator'])
        wx.CallAfter(self._evaluateStep, searchID)

    def _evaluateStep(self, searchID):
        if not self._isCurrent(searchID):
            return
        search = self.search
        evaluator = search['evaluator']
        constraints = search['settings']['constraints']
        singlePosition = len(self.positions) == 1
        deadline = time.time() + STEP_BUDGET
        queue = search['queue']
        while queue and time.time() < deadline:
            typeID, candidate = queue.pop()
            search['done'] += 1
            try:
                evaluated = evaluator.evaluateSingle(self.groups[typeID][0], candidate)
            except Exception as e:
                pyfalog.warning('Failed to evaluate candidate {}:\n{}', candidate.moduleID, traceback.format_exc())
                search['failures'] = search.get('failures', 0) + 1
                search.setdefault('firstFailure', '{}: {}'.format(type(e).__name__, e))
                continue
            if evaluated is None or not passesEach(evaluated, constraints):
                continue
            # With one module to replace, single results are exact and can be filtered completely right away
            if singlePosition:
                stats = {'price': candidate.price, **evaluated.moduleStats, **evaluated.fitStats}
                if not passesTotal(stats, constraints):
                    continue
            search['evaluated'][typeID].append(evaluated)
        self.gauge.SetValue(search['done'])
        self.statusLabel.SetLabel(_t('Evaluating {} / {} contracts...').format(search['done'], search['total']))
        if queue:
            wx.CallAfter(self._evaluateStep, searchID)
        else:
            self._startRanking(searchID)

    def _startRanking(self, searchID):
        search = self.search
        settings = search['settings']
        groups = [(self.groups[typeID], pool) for typeID, pool in search['evaluated'].items()]
        if any(len(pool) < len(positions) for positions, pool in groups):
            message = _t('Not enough matching contracts ({} fetched, {} pass the filters)').format(
                search['fetchedCount'], sum(len(p) for _, p in groups))
            if search.get('failures'):
                message += '; {} {} ({})'.format(
                    search['failures'], _t('could not be evaluated'), search['firstFailure'])
            self._finish(message)
            return
        groups, pruned = pruneGroups(groups, settings['sortStat'], settings['descending'])
        search['pruned'] = pruned
        exactSingles = len(self.positions) == 1
        wanted = settings['count'] if exactSingles else settings['count'] * VERIFY_FACTOR
        combinations = countCombinations(groups)
        self.gauge.Pulse()
        self.statusLabel.SetLabel(_t('Ranking {:,} combinations...').format(combinations))
        baseFitStats = search['evaluator'].baseFitStats
        fitStatKeys = [s.key for s in FIT_STATS]

        def worker():
            try:
                ranked = rankSets(
                    groups, settings['constraints'], settings['sortStat'], settings['descending'], wanted,
                    baseFitStats, fitStatKeys, isCancelled=lambda: search['cancelled'])
                wx.CallAfter(self._onRanked, searchID, ranked, exactSingles, None)
            except Exception as e:
                pyfalog.error('Ranking failed:\n{}', traceback.format_exc())
                wx.CallAfter(self._onRanked, searchID, None, exactSingles, e)

        threading.Thread(target=worker, name='AbyssalRank', daemon=True).start()

    def _onRanked(self, searchID, ranked, exact, error):
        if not self._isCurrent(searchID):
            return
        if error is not None:
            self._finish(_t('Ranking failed: {}').format(error))
            return
        search = self.search
        if exact:
            for resultSet in ranked:
                resultSet.exact = True
            self._showResults(ranked)
            return
        # Sets were ranked by estimates, recalculate the best ones with all modules fitted together
        search['verifyQueue'] = list(ranked)
        search['verified'] = []
        self.gauge.SetRange(max(1, len(ranked)))
        self.gauge.SetValue(0)
        wx.CallAfter(self._verifyStep, searchID)

    def _verifyStep(self, searchID):
        if not self._isCurrent(searchID):
            return
        search = self.search
        evaluator = search['evaluator']
        constraints = search['settings']['constraints']
        queue = search['verifyQueue']
        deadline = time.time() + STEP_BUDGET
        while queue and time.time() < deadline:
            estimated = queue.pop(0)
            assignments = list(zip(estimated.positions, [m.candidate for m in estimated.members]))
            try:
                result = evaluator.evaluate(assignments)
            except Exception:
                pyfalog.warning('Failed to verify set:\n{}', traceback.format_exc())
                continue
            if result is None:
                continue
            moduleStatsByPos, fitStats = result
            stats = exactStats(estimated.members, estimated.positions, moduleStatsByPos, fitStats)
            if passesTotal(stats, constraints):
                search['verified'].append(ResultSet(
                    members=estimated.members, positions=estimated.positions, stats=stats, exact=True))
        self.gauge.SetValue(self.gauge.GetRange() - len(queue))
        self.statusLabel.SetLabel(_t('Verifying best sets, {} left...').format(len(queue)))
        if queue:
            wx.CallAfter(self._verifyStep, searchID)
            return
        settings = search['settings']
        verified = sorted(search['verified'], key=sortKeyFunc(settings['sortStat'], settings['descending']))
        self._showResults(verified[:settings['count']])

    def _showResults(self, results):
        search = self.search
        self.results = results
        self.fillResults()
        notes = [_t('{} results from {} contracts in {:.1f} s').format(
            len(results), search['fetchedCount'], time.time() - search['started'])]
        skipped = search.get('skipped') or {}
        if skipped.get('bundle'):
            notes.append(_t('{} multi-item contracts skipped').format(skipped['bundle']))
        if search.get('pruned'):
            notes.append(_t('too many combinations, only the best candidates of each type were combined'))
        self._finish('; '.join(notes))

    def _finish(self, message):
        self._setBusy(False)
        self.gauge.SetValue(0)
        self.statusLabel.SetLabel(message)
        if self.search is not None:
            self.search['cancelled'] = True

    def cancelSearch(self):
        if self.search is not None and not self.search['cancelled']:
            self.search['cancelled'] = True
            self.statusLabel.SetLabel(_t('Cancelled'))
        self._setBusy(False)
        self.gauge.SetValue(0)

    def _setBusy(self, busy):
        self.searchBtn.Enable(not busy)
        self.refreshBtn.Enable(not busy)
        self.cancelBtn.Enable(busy)

    # Results

    def _baseRowFrom(self, evaluator):
        fit = self.getFit()
        stats = {'price': None, **evaluator.baseFitStats}
        self.originalModuleStats = {}
        self.originalNames = {}
        for position in self.positions:
            moduleStats = evaluator.originalStats(position)
            self.originalModuleStats[position] = moduleStats
            self.originalNames[position] = _moduleName(fit.modules[position])
            for key, value in moduleStats.items():
                stats[key] = stats.get(key, 0) + value
        self.baseFitStats = dict(evaluator.baseFitStats)
        self.baseRow = stats

    def clearResults(self):
        self.results = []
        self.baseRow = None
        self.resultList.ClearAll()
        self.clearDetails()
        self._updateButtons()

    def clearDetails(self):
        self.moduleDetails.ClearAll()
        self.fitDetails.ClearAll()
        self.detailMembers = []

    def resultColumns(self):
        settings = self.search['settings'] if self.search else None
        sortStat = settings['sortStat'] if settings else self.sortStat()
        columns = [PRICE_STAT]
        for stat in [sortStat] + [c.stat for c in (settings['constraints'] if settings else ())]:
            if stat.key not in {s.key for s in columns}:
                columns.append(stat)
        for key in ('cpuLeft', 'pgLeft'):
            stat = next(s for s in FIT_STATS if s.key == key)
            if stat.key not in {s.key for s in columns}:
                columns.append(stat)
        return columns

    def fillResults(self):
        self.resultList.ClearAll()
        columns = self.resultColumns()
        self.resultList.InsertColumn(0, '#', width=40)
        for i, stat in enumerate(columns):
            self.resultList.InsertColumn(i + 1, statLabel(stat), width=110)
        self.resultList.InsertColumn(len(columns) + 1, _t('Modules'), width=420)
        if self.baseRow is not None:
            idx = self.resultList.InsertItem(0, '')
            for i, stat in enumerate(columns):
                self.resultList.SetItem(idx, i + 1, stat.format(self.baseRow.get(stat.key)))
            self.resultList.SetItem(idx, len(columns) + 1, _t('(currently fitted)'))
            self.resultList.SetItemTextColour(idx, wx.SystemSettings.GetColour(wx.SYS_COLOUR_GRAYTEXT))
        for n, resultSet in enumerate(self.results):
            idx = self.resultList.InsertItem(self.resultList.GetItemCount(), str(n + 1))
            for i, stat in enumerate(columns):
                self.resultList.SetItem(idx, i + 1, stat.format(resultSet.stats.get(stat.key)))
            self.resultList.SetItem(idx, len(columns) + 1, ' | '.join(
                _candidateName(m.candidate) for m in resultSet.members))
        self._updateButtons()

    def selectedResult(self):
        idx = self.resultList.GetFirstSelected()
        offset = 1 if self.baseRow is not None else 0
        if idx < offset or idx - offset >= len(self.results):
            return None
        return self.results[idx - offset]

    def _updateButtons(self):
        enable = self.selectedResult() is not None
        for btn in (self.applyBtn, self.mutamarketBtn, self.contractBtn):
            btn.Enable(enable)

    def OnResultSelected(self, event):
        self._updateButtons()
        resultSet = self.selectedResult()
        if resultSet is None:
            self.clearDetails()
            return
        self.fillModuleDetails(resultSet)
        self.fillFitDetails(resultSet)

    def fillModuleDetails(self, resultSet):
        fit = self.getFit()
        listCtrl = self.moduleDetails
        listCtrl.ClearAll()
        self.detailMembers = []
        originals = self.originalModuleStats
        statDefs = [
            s for s in self.stats if s.kind == KIND_MODULE and (
                any(s.key in m.moduleStats for m in resultSet.members)
                or any(s.key in originals.get(p, {}) for p in resultSet.positions))]
        fixedColumns = (
            (_t('Slot'), 55), (_t('Module'), 290), (_t('Price'), 70), (_t('Estimate'), 70), (_t('Contract'), 80))
        for i, (label, width) in enumerate(fixedColumns):
            listCtrl.InsertColumn(i, label, width=width)
        for i, stat in enumerate(statDefs):
            listCtrl.InsertColumn(len(fixedColumns) + i, _statShortLabel(stat), width=125)
        grey = wx.SystemSettings.GetColour(wx.SYS_COLOUR_GRAYTEXT)
        for member, position in zip(resultSet.members, resultSet.positions):
            slot = slotLabel(fit, position) if fit is not None else str(position)
            original = originals.get(position, {})
            # Module which gets replaced, for comparison
            idx = listCtrl.InsertItem(listCtrl.GetItemCount(), slot)
            listCtrl.SetItem(idx, 1, '{} ({})'.format(self.originalNames.get(position, ''), _t('fitted')))
            for i, stat in enumerate(statDefs):
                listCtrl.SetItem(idx, len(fixedColumns) + i, stat.format(original.get(stat.key)))
            listCtrl.SetItemTextColour(idx, grey)
            self.detailMembers.append(None)
            # Replacement
            c = member.candidate
            idx = listCtrl.InsertItem(listCtrl.GetItemCount(), slot)
            listCtrl.SetItem(idx, 1, _candidateName(c))
            listCtrl.SetItem(idx, 2, formatIsk(c.price))
            listCtrl.SetItem(idx, 3, formatIsk(c.estimatedValue) if c.estimatedValue else '')
            listCtrl.SetItem(idx, 4, str(c.contractID or ''))
            for i, stat in enumerate(statDefs):
                value = member.moduleStats.get(stat.key)
                text = stat.format(value)
                delta = formatDelta(stat, value, original.get(stat.key))
                if text and delta:
                    text = '{} ({})'.format(text, delta)
                listCtrl.SetItem(idx, len(fixedColumns) + i, text)
            self.detailMembers.append(member)

    def fillFitDetails(self, resultSet):
        listCtrl = self.fitDetails
        listCtrl.ClearAll()
        base = self.baseFitStats
        listCtrl.InsertColumn(0, '', width=110)
        for i, stat in enumerate(FIT_STATS):
            listCtrl.InsertColumn(i + 1, _statShortLabel(stat), width=105)
        rows = (
            (_t('Currently fitted'), lambda s: s.format(base.get(s.key))),
            (_t('With this set'), lambda s: s.format(resultSet.stats.get(s.key))),
            (_t('Change'), lambda s: formatDelta(s, resultSet.stats.get(s.key), base.get(s.key))))
        for label, valueFunc in rows:
            idx = listCtrl.InsertItem(listCtrl.GetItemCount(), label)
            for i, stat in enumerate(FIT_STATS):
                listCtrl.SetItem(idx, i + 1, valueFunc(stat))
        listCtrl.SetItemTextColour(0, wx.SystemSettings.GetColour(wx.SYS_COLOUR_GRAYTEXT))

    def _detailMember(self, index):
        if 0 <= index < len(self.detailMembers):
            return self.detailMembers[index]
        return None

    def OnModuleDetailActivated(self, event):
        member = self._detailMember(event.GetIndex())
        if member is not None:
            wx.LaunchDefaultBrowser(member.candidate.url)

    def OnModuleDetailRightClick(self, event):
        member = self._detailMember(event.GetIndex())
        if member is None:
            return
        menu = wx.Menu()
        openItem = menu.Append(wx.ID_ANY, _t('Open on Mutamarket'))
        copyItem = menu.Append(wx.ID_ANY, _t('Copy contract link'))
        self.Bind(wx.EVT_MENU, lambda e: wx.LaunchDefaultBrowser(member.candidate.url), openItem)
        self.Bind(wx.EVT_MENU, lambda e: self._copyLinks([member]), copyItem)
        self.PopupMenu(menu)
        menu.Destroy()

    def OnResultRightClick(self, event):
        if self.selectedResult() is None:
            return
        menu = wx.Menu()
        for label, handler in (
            (_t('Apply to fit'), self.applySelected),
            (_t('Open on Mutamarket'), self.openMutamarket),
            (_t('Copy contract links'), self.copyContracts),
        ):
            item = menu.Append(wx.ID_ANY, label)
            self.Bind(wx.EVT_MENU, lambda e, h=handler: h(), item)
        self.PopupMenu(menu)
        menu.Destroy()

    def applySelected(self):
        resultSet = self.selectedResult()
        fit = self.getFit()
        if resultSet is None or fit is None:
            return
        if not self.targetsValid(fit):
            wx.MessageBox(_t('The fit changed since the search, modules are not where they were.'),
                          _t('Abyssal Search'), wx.OK | wx.ICON_WARNING, self)
            return
        replacements = [
            (position, m.candidate.typeID, m.candidate.sourceTypeID, m.candidate.mutaplasmidID, m.candidate.mutations)
            for m, position in zip(resultSet.members, resultSet.positions)]
        self.mainFrame.command.Submit(cmd.GuiReplaceLocalModulesWithMutatedCommand(
            fitID=self.fitID, replacements=replacements))

    def openMutamarket(self):
        resultSet = self.selectedResult()
        if resultSet is None:
            return
        for member in resultSet.members:
            wx.LaunchDefaultBrowser(member.candidate.url)

    def copyContracts(self):
        resultSet = self.selectedResult()
        if resultSet is None:
            return
        self._copyLinks(resultSet.members)

    def _copyLinks(self, members):
        toClipboard('\n'.join(m.candidate.contractLink for m in members))
        self.statusLabel.SetLabel(_t('Contract links copied, paste them into an EVE chat or notepad'))

    # Events

    def OnFitChanged(self, event):
        event.Skip()
        if self.fitID not in getattr(event, 'fitIDs', ()):
            return
        fit = self.getFit()
        if self.targetsValid(fit):
            self._updateTargetLabel(fit)
            self.Layout()
        else:
            self.statusLabel.SetLabel(_t('The fit changed; right click the modules again to search for them.'))

    def OnFitRemoved(self, event):
        event.Skip()
        if getattr(event, 'fitID', None) == self.fitID:
            self.cancelSearch()
            self.Close()

    def kbEvent(self, event):
        if event.GetKeyCode() == wx.WXK_ESCAPE and event.GetModifiers() == wx.MOD_NONE:
            self.Close()
            return
        event.Skip()

    def OnClose(self, event):
        self.cancelSearch()
        self.mainFrame.Unbind(GE.FIT_CHANGED, handler=self.OnFitChanged)
        self.mainFrame.Unbind(GE.FIT_REMOVED, handler=self.OnFitRemoved)
        type(self)._instance = None
        event.Skip()


def slotLabel(fit, position):
    mod = fit.modules[position]
    rackIndex = sum(1 for m in fit.modules[:position] if m.slot == mod.slot)
    return '{} {}'.format(SLOT_NAMES.get(mod.slot, mod.slot), rackIndex + 1)


def _statShortLabel(stat):
    if not stat.unit or stat.unit == stat.label:
        return stat.label
    return '{} ({})'.format(stat.label, stat.unit)


def formatDelta(stat, new, old):
    """Change of a stat as text, e.g. '+12.5 HP'; empty when there is nothing to compare."""
    if new is None or old is None:
        return ''
    if math.isinf(new) or math.isinf(old):
        if new == old:
            return ''
        return _t('stable') if math.isinf(new) else _t('unstable')
    diff = new - old
    if abs(diff) < 1e-9:
        return '±0'
    return '{}{}'.format('+' if diff > 0 else '−', stat.format(abs(diff)))


def _moduleName(mod):
    return mod.fullName if mod.isMutated else mod.item.name


def _candidateName(candidate):
    grade = candidate.mutaplasmidName.split(' ')[0] if candidate.mutaplasmidName else ''
    if candidate.mutaplasmidName.startswith('Glorified'):
        grade = ' '.join(candidate.mutaplasmidName.split(' ')[:2])
    return '{} ({})'.format(candidate.sourceTypeName, grade) if grade else candidate.sourceTypeName
