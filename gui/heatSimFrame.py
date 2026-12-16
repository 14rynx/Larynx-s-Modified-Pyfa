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
Heat simulator window: tick accurate overheat simulation of one rack of the active fit (see service.heatSim).

Top: settings. Below, in resizable panes: modules of the rack (the checkbox decides if a module is
overheated), the module activity timeline (right click a cycle to toggle overheat, drag it to delay it and
everything after it; grey blocks are reloads), simulation results per second, and the damage distribution
of a selected cell. Timeline and results share the time axis: scroll to zoom, middle drag to pan.
"""

import copy
import threading
import traceback

# noinspection PyPackageRequirements
import wx
from logbook import Logger

import gui.globalEvents as GE
import gui.mainFrame
from eos.const import FittingSlot
from graphs.gui.canvasPanel import graphFrame_enabled
from gui.auxWindow import AuxiliaryFrame
from gui.bitmap_loader import BitmapLoader
from service.fit import Fit
from service.heatSim import (
    METRIC_BURNOUT, METRIC_EXPECTED, METRIC_MAX, METRIC_NO_DAMAGE,
    SimResult, buildDefaultCycles, moveCycle, toggleCycle)
from service.heatSim.fitRack import extractRack

if graphFrame_enabled:
    import numpy as np
    from matplotlib.backends.backend_wxagg import FigureCanvasWxAgg as Canvas
    from matplotlib.collections import PolyCollection
    from matplotlib.colors import LinearSegmentedColormap
    from matplotlib.figure import Figure

pyfalog = Logger(__name__)
_t = wx.GetTranslation

RACKS = (
    (FittingSlot.HIGH, _t('High slots')),
    (FittingSlot.MED, _t('Mid slots')),
    (FittingSlot.LOW, _t('Low slots')))

DISPLAY_METRICS = (
    (METRIC_EXPECTED, _t('Expected heat damage')),
    (METRIC_MAX, _t('Max heat damage')),
    (METRIC_BURNOUT, _t('Chance of burnout')),
    (METRIC_NO_DAMAGE, _t('Chance of no damage')))

HOT_COLOR = '#d9534f'
COLD_COLOR = '#5cb85c'
RELOAD_COLOR = '#9e9e9e'
RELOAD_EDGE = '#5a5a5a'
REFRESH_DELAY = 150
DRAG_SIM_DELAY = 120

# Plot margins in pixels; timeline and results use the same horizontal ones so their time axes line up
LEFT_PX = 190
RIGHT_PX = 14
TOP_PX = 22
BOTTOM_PX = 42
MIN_ZOOM_SPAN = 3  # seconds
ZOOM_STEP = 0.8

HINT = _t('Right click a cycle to toggle overheat, drag a cycle to delay it. '
          'Scroll to zoom, middle drag to pan. Click results to see details.')

# Colors as in the original simulator: blue -> green -> yellow -> orange -> red
if graphFrame_enabled:
    VALUE_CMAP = LinearSegmentedColormap.from_list('heat', [
        (0.0, (0, 0, 1)), (0.4, (0, 1, 0)), (0.5, (1, 1, 0)), (0.6, (1, 0.65, 0)), (0.8, (1, 0, 0)), (1.0, (1, 0, 0))])


class _RackState:
    """Everything kept per rack between fit updates: schedules can be edited by hand."""

    def __init__(self):
        self.signature = None
        self.overheat = []  # per position
        self.cycles = []  # per position, list of Cycle


class HeatSimFrame(AuxiliaryFrame):

    def __init__(self, parent, slot=None):
        super().__init__(parent, title=_t('Heat Simulator'), size=(1200, 880), resizeable=True)
        self.mainFrame = gui.mainFrame.MainFrame.getInstance()
        self.SetIcon(wx.Icon(BitmapLoader.getBitmap('state_overheated_small', 'gui')))

        self.fitID = None
        self.rackData = None
        self.rackStates = {}
        self.result = None
        self.resultKey = None
        self.emptyMessage = None
        self.simGeneration = 0
        self.cursor = None  # (tick, row)
        self.dragging = None  # (position, cycle index, offset)
        self.panning = None  # (start pixel x, xlim at start, axes width in pixels)
        self.viewXlim = None  # None means whole simulation
        self.timelineAx = None
        self.resultsAx = None

        mainSizer = wx.BoxSizer(wx.VERTICAL)
        mainSizer.Add(self._buildSettings(slot), 0, wx.EXPAND | wx.ALL, 5)

        # Resizable panes: module list above (timeline over results | details)
        splitterStyle = wx.SP_LIVE_UPDATE | wx.SP_3DSASH
        self.mainSplitter = wx.SplitterWindow(self, style=splitterStyle)
        self.moduleList = wx.ListCtrl(self.mainSplitter, style=wx.LC_REPORT | wx.LC_SINGLE_SEL)
        self.moduleList.EnableCheckBoxes(True)
        columns = (
            (_t('Heat'), 45), ('#', 30), (_t('Module'), 260), (_t('Cycle'), 60), (_t('Hot cycle'), 70),
            (_t('Heat / s'), 65), (_t('Heat dmg'), 70), (_t('HP'), 45), (_t('Reload'), 95),
            (_t('Burnout at end'), 100), (_t('50% burnout at'), 100))
        for i, (name, width) in enumerate(columns):
            self.moduleList.InsertColumn(i, name, width=width)
        self.moduleList.Bind(wx.EVT_LIST_ITEM_CHECKED, self.OnModuleChecked)
        self.moduleList.Bind(wx.EVT_LIST_ITEM_UNCHECKED, self.OnModuleChecked)
        self._fillingList = False

        self.plotSplitter = wx.SplitterWindow(self.mainSplitter, style=splitterStyle)
        self.timeSplitter = wx.SplitterWindow(self.plotSplitter, style=splitterStyle)
        self.timelineFigure, self.timelineCanvas = self._makeCanvas(self.timeSplitter)
        self.resultsFigure, self.resultsCanvas = self._makeCanvas(self.timeSplitter)
        self.detailsFigure, self.detailsCanvas = self._makeCanvas(self.plotSplitter)

        self.timeSplitter.SplitHorizontally(self.timelineCanvas, self.resultsCanvas)
        self.timeSplitter.SetSashGravity(0.45)
        self.plotSplitter.SplitVertically(self.timeSplitter, self.detailsCanvas, -300)
        self.plotSplitter.SetSashGravity(1.0)
        self.mainSplitter.SplitHorizontally(self.moduleList, self.plotSplitter, 170)
        self.mainSplitter.SetSashGravity(0.0)
        for splitter in (self.mainSplitter, self.plotSplitter, self.timeSplitter):
            splitter.SetMinimumPaneSize(60)
        mainSizer.Add(self.mainSplitter, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, 5)

        self.timelineCanvas.mpl_connect('button_press_event', self.OnTimelinePress)
        self.timelineCanvas.mpl_connect('motion_notify_event', self.OnTimelineMotion)
        self.resultsCanvas.mpl_connect('button_press_event', self.OnResultsPress)
        self.resultsCanvas.mpl_connect('motion_notify_event', self.OnResultsMotion)
        for canvas in (self.timelineCanvas, self.resultsCanvas):
            canvas.mpl_connect('button_release_event', self.OnMplRelease)
            canvas.mpl_connect('scroll_event', self.OnMplScroll)
        self.timelineCanvas.mpl_connect('resize_event', lambda e: self._onCanvasResize(self.timelineFigure))
        self.resultsCanvas.mpl_connect('resize_event', lambda e: self._onCanvasResize(self.resultsFigure))
        self.detailsCanvas.mpl_connect('resize_event', lambda e: self._onCanvasResize(self.detailsFigure))

        self.statusLabel = wx.StaticText(self, label=HINT)
        mainSizer.Add(self.statusLabel, 0, wx.EXPAND | wx.ALL, 5)
        self.SetSizer(mainSizer)

        self.refreshTimer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self.OnRefreshTimer, self.refreshTimer)
        self.simTimer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self.OnSimTimer, self.simTimer)

        self.Bind(wx.EVT_CLOSE, self.OnClose)
        self.Bind(wx.EVT_CHAR_HOOK, self.kbEvent)
        self.mainFrame.Bind(GE.FIT_CHANGED, self.OnFitChanged)
        self.mainFrame.Bind(GE.FIT_REMOVED, self.OnFitChanged)

        self.refreshFromFit()

    @classmethod
    def openOne(cls, parent, *args, slot=None, **kwargs):
        if not graphFrame_enabled:
            wx.MessageBox(_t('Heat simulator needs matplotlib, which failed to load.'), _t('Heat Simulator'))
            return None
        frame = super().openOne(parent, *args, slot=slot, **kwargs)
        if slot is not None and frame.getSlot() != slot:
            frame.setSlot(slot)
        return frame

    # Layout

    def _makeCanvas(self, parent):
        figure = Figure(figsize=(4, 3))
        canvas = Canvas(parent, -1, figure)
        canvas.SetMinSize((120, 60))
        return figure, canvas

    def _buildSettings(self, slot):
        box = wx.BoxSizer(wx.VERTICAL)

        row1 = wx.BoxSizer(wx.HORIZONTAL)
        self.rackChoice = wx.Choice(self, choices=[label for _, label in RACKS])
        self.rackChoice.SetSelection(next((i for i, (s, _) in enumerate(RACKS) if s == slot), 0))
        self.rackChoice.Bind(wx.EVT_CHOICE, self.OnRackChanged)
        self.durationCtrl = wx.SpinCtrl(self, min=10, max=3600, initial=120, size=(80, -1))
        self.heatUntilCtrl = wx.SpinCtrl(self, min=0, max=3600, initial=60, size=(80, -1))
        self.startHeatCtrl = wx.SpinCtrlDouble(self, min=0, max=100, initial=0, inc=1, size=(80, -1))
        self.reloadCheck = wx.CheckBox(self, label=_t('Reloads'))
        self.reloadCheck.SetValue(True)
        self.reloadCheck.SetToolTip(_t('Modules stop cycling while reloading when they run out of charges'))
        self.metricChoice = wx.Choice(self, choices=[label for _, label in DISPLAY_METRICS])
        self.metricChoice.SetSelection(0)
        resetBtn = wx.Button(self, label=_t('Reset timeline'))
        resetBtn.Bind(wx.EVT_BUTTON, self.OnResetTimeline)
        zoomBtn = wx.Button(self, label=_t('Reset zoom'))
        zoomBtn.Bind(wx.EVT_BUTTON, lambda e: self.resetZoom())
        for label, ctrl in (
            (_t('Rack'), self.rackChoice), (_t('Simulate (s)'), self.durationCtrl),
            (_t('Overheat until (s)'), self.heatUntilCtrl), (_t('Start heat (%)'), self.startHeatCtrl)
        ):
            row1.Add(wx.StaticText(self, label=label), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)
            row1.Add(ctrl, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 12)
        row1.Add(self.reloadCheck, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 12)
        row1.Add(resetBtn, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)
        row1.Add(zoomBtn, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 12)
        row1.AddStretchSpacer()
        row1.Add(wx.StaticText(self, label=_t('Show')), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)
        row1.Add(self.metricChoice, 0, wx.ALIGN_CENTER_VERTICAL)
        box.Add(row1, 0, wx.EXPAND | wx.BOTTOM, 4)

        for ctrl in (self.durationCtrl, self.heatUntilCtrl):
            ctrl.Bind(wx.EVT_SPINCTRL, self.OnScheduleSettingChanged)
            ctrl.Bind(wx.EVT_TEXT, self.OnScheduleSettingChanged)
        self.reloadCheck.Bind(wx.EVT_CHECKBOX, self.OnScheduleSettingChanged)
        self.startHeatCtrl.Bind(wx.EVT_SPINCTRLDOUBLE, self.OnSimSettingChanged)
        self.startHeatCtrl.Bind(wx.EVT_TEXT, self.OnSimSettingChanged)
        self.metricChoice.Bind(wx.EVT_CHOICE, lambda e: self.drawResults())

        # Rack values come from the fit and are shown for information only
        self.rackInfoLabel = wx.StaticText(self, label='')
        self.rackInfoLabel.SetToolTip(_t(
            'Attenuation: damage chance multiplier per slot of distance (ship attribute).\n'
            'Filled slots: online high/mid/low modules over high/mid/low/rig slots, scales damage chance.\n'
            'Heat generation: ship multiplier on the heat modules produce while overheated.'))
        box.Add(self.rackInfoLabel, 0, wx.EXPAND)
        return box

    # Accessors

    def getSlot(self):
        return RACKS[self.rackChoice.GetSelection()][0]

    def setSlot(self, slot):
        for i, (s, _) in enumerate(RACKS):
            if s == slot:
                self.rackChoice.SetSelection(i)
        self.cursor = None
        self.refreshFromFit()

    def rackState(self):
        return self.rackStates.setdefault((self.fitID, self.getSlot()), _RackState())

    @property
    def duration(self):
        return self.durationCtrl.GetValue()

    @property
    def heatUntil(self):
        return self.heatUntilCtrl.GetValue()

    def metric(self):
        return DISPLAY_METRICS[self.metricChoice.GetSelection()][0]

    # Data

    def _showNoData(self, message):
        self.rackData = None
        self.result = None
        self.emptyMessage = message
        self.rackInfoLabel.SetLabel('')
        self.fillModuleList()
        self.draw()

    def refreshFromFit(self):
        self.fitID = self.mainFrame.getActiveFit()
        fit = Fit.getInstance().getFit(self.fitID) if self.fitID is not None else None
        if fit is None or fit.ship is None:
            self.SetTitle(_t('Heat Simulator'))
            self._showNoData(_t('No fit selected'))
            return
        self.SetTitle('{} - {} ({})'.format(_t('Heat Simulator'), fit.name, fit.ship.item.name))
        if fit.isStructure:
            self._showNoData(_t('Structures do not overheat'))
            return
        if self.resultKey != (self.fitID, self.getSlot()):
            # Results of another rack must not be shown against this one while it is being simulated
            self.result = None
        try:
            self.rackData = extractRack(fit, self.getSlot())
        except Exception as e:
            pyfalog.error('Failed to extract rack data:\n{}', traceback.format_exc())
            self._showNoData('{}\n{}: {}'.format(_t('Could not read the fit'), type(e).__name__, e))
            return
        self.emptyMessage = None
        state = self.rackState()
        if state.signature != self.rackData.signature:
            state.signature = self.rackData.signature
            state.overheat = list(self.rackData.overheatedInFit)
            self._rebuildCycles(state)
        self.updateRackInfo()
        self.fillModuleList()
        self.drawTimeline()
        self.runSimulation()

    def _rebuildCycles(self, state, positions=None):
        rack = self.rackData
        if positions is None:
            positions = range(len(rack.modules))
            state.cycles = [[] for _ in rack.modules]
        for pos in positions:
            module = rack.modules[pos]
            overheat = state.overheat[pos]
            state.cycles[pos] = buildDefaultCycles(
                module, overheat=overheat, heatUntil=self.heatUntil, duration=self.duration,
                keepCycling=overheat or rack.activeInFit[pos], withReloads=self.reloadCheck.GetValue())

    def updateRackInfo(self):
        rack = self.rackData
        self.rackInfoLabel.SetLabel('{}: {:.3f}     {}: {} / {}     {}: {:.0%}'.format(
            _t('Attenuation'), rack.params.attenuation,
            _t('Filled slots'), rack.filledSlots, rack.totalSlots,
            _t('Ship heat generation'), rack.params.heatGenerationMultiplier))

    def currentParams(self):
        params = copy.copy(self.rackData.params)
        params.startHeat = self.startHeatCtrl.GetValue() / 100
        return params

    def simModules(self):
        """Copy of rack modules with current schedules attached, safe to hand to another thread."""
        state = self.rackState()
        modules = []
        for module, cycles in zip(self.rackData.modules, state.cycles):
            module = copy.copy(module)
            module.cycles = [copy.copy(c) for c in cycles]
            modules.append(module)
        return modules

    # List

    def fillModuleList(self):
        self._fillingList = True
        try:
            self.moduleList.DeleteAllItems()
            if self.rackData is None:
                return
            state = self.rackState()
            for pos, module in enumerate(self.rackData.modules):
                idx = self.moduleList.InsertItem(self.moduleList.GetItemCount(), '')
                self.moduleList.SetItem(idx, 1, str(pos + 1))
                if not module.present:
                    self.moduleList.SetItem(idx, 2, _t('(empty)'))
                    self.moduleList.SetItemTextColour(idx, wx.SystemSettings.GetColour(wx.SYS_COLOUR_GRAYTEXT))
                    continue
                self.moduleList.SetItem(idx, 2, module.name)
                self.moduleList.SetItem(idx, 3, _fmtTime(module.coldCycleTime))
                self.moduleList.SetItem(idx, 4, _fmtTime(module.hotCycleTime))
                self.moduleList.SetItem(idx, 5, '{:.0%}'.format(module.heatGeneration) if module.heatGeneration else '')
                self.moduleList.SetItem(idx, 6, '{:.3g}'.format(module.heatDamage) if module.heatDamage else '')
                self.moduleList.SetItem(idx, 7, '{:.0f}'.format(module.hp))
                if module.shotsBeforeReload:
                    self.moduleList.SetItem(idx, 8, '{}x / {}'.format(
                        module.shotsBeforeReload, _fmtTime(module.reloadTime)))
                if module.canOverheat:
                    self.moduleList.CheckItem(idx, state.overheat[pos])
                else:
                    self.moduleList.SetItemTextColour(idx, wx.SystemSettings.GetColour(wx.SYS_COLOUR_GRAYTEXT))
            self.updateListResults()
        finally:
            self._fillingList = False

    def updateListResults(self):
        if self.rackData is None:
            return
        for pos, module in enumerate(self.rackData.modules):
            if pos >= self.moduleList.GetItemCount() or not module.present:
                continue
            burnText = halfText = ''
            result = self._usableResult()
            if result is not None:
                burnout = result.metrics[METRIC_BURNOUT][pos]
                if burnout:
                    burnText = '{:.1%}'.format(burnout[-1])
                    tick = result.firstTickReaching(pos, METRIC_BURNOUT, 0.5)
                    halfText = '{} s'.format(tick) if tick is not None else ''
            self.moduleList.SetItem(pos, 9, burnText)
            self.moduleList.SetItem(pos, 10, halfText)

    # Simulation

    def runSimulation(self):
        self.simTimer.Stop()
        if self.rackData is None:
            self.result = None
            self.drawResults()
            self.drawDetails()
            return
        self.simGeneration += 1
        generation = self.simGeneration
        key = (self.fitID, self.getSlot())
        params = self.currentParams()
        modules = self.simModules()
        ticks = self.duration + 1

        def worker():
            try:
                result = SimResult(params, modules, ticks)
            except Exception:
                pyfalog.error('Heat simulation failed:\n{}', traceback.format_exc())
                result = None
            wx.CallAfter(self._onSimDone, generation, key, result)

        threading.Thread(target=worker, name='HeatSim', daemon=True).start()

    def _onSimDone(self, generation, key, result):
        if not self or generation != self.simGeneration:
            return
        self.result = result
        self.resultKey = key
        self.updateListResults()
        self.drawResults()
        self.drawDetails()

    def _usableResult(self):
        result = self.result
        if result is None or self.rackData is None or len(result.modules) != len(self.rackData.modules):
            return None
        return result

    def scheduleSimulation(self, delay=DRAG_SIM_DELAY):
        self.simTimer.Stop()
        self.simTimer.Start(delay, True)

    # Zoom

    def _fullXlim(self):
        return 0, self.duration

    def _xlim(self):
        return self.viewXlim or self._fullXlim()

    def _setXlim(self, lo, hi):
        fullLo, fullHi = self._fullXlim()
        span = min(max(hi - lo, MIN_ZOOM_SPAN), fullHi - fullLo)
        if span >= fullHi - fullLo:
            self.viewXlim = None
        else:
            lo = min(max(lo, fullLo), fullHi - span)
            self.viewXlim = (lo, lo + span)
        lo, hi = self._xlim()
        for ax, canvas in ((self.timelineAx, self.timelineCanvas), (self.resultsAx, self.resultsCanvas)):
            if ax is not None and ax.figure is not None:
                ax.set_xlim(lo, hi)
                canvas.draw_idle()

    def resetZoom(self):
        self._setXlim(*self._fullXlim())

    def OnMplScroll(self, event):
        if event.inaxes is None or event.inaxes not in (self.timelineAx, self.resultsAx) or event.xdata is None:
            return
        lo, hi = self._xlim()
        factor = ZOOM_STEP if event.step > 0 else 1 / ZOOM_STEP
        x = event.xdata
        self._setXlim(x - (x - lo) * factor, x + (hi - x) * factor)

    def _startPan(self, event):
        ax = event.inaxes
        self.panning = (event.x, self._xlim(), ax.bbox.width)

    def _continuePan(self, event):
        startX, (lo, hi), widthPx = self.panning
        if event.x is None or not widthPx:
            return
        shift = (event.x - startX) * (hi - lo) / widthPx
        self._setXlim(lo - shift, hi - shift)

    # Drawing

    def _rowLabels(self):
        labels = []
        for pos, module in enumerate(self.rackData.modules):
            name = module.name if module.present else _t('(empty)')
            if len(name) > 28:
                name = name[:27] + '…'
            labels.append('{} {}'.format(pos + 1, name))
        return labels

    def _prepareFigure(self, figure, canvas):
        figure.clear()
        faceClr = _sysColor(wx.SYS_COLOUR_BTNFACE)
        figure.set_facecolor(faceClr)
        canvas.SetBackgroundColour(wx.SystemSettings.GetColour(wx.SYS_COLOUR_BTNFACE))
        return _sysColor(wx.SYS_COLOUR_WINDOWTEXT)

    def _themeAxes(self, ax, textClr):
        ax.set_facecolor(_sysColor(wx.SYS_COLOUR_WINDOW))
        ax.tick_params(colors=textClr, which='both', labelsize=8)
        ax.xaxis.label.set_color(textClr)
        ax.yaxis.label.set_color(textClr)
        ax.title.set_color(textClr)
        for spine in ax.spines.values():
            spine.set_color(textClr)

    def _applyMargins(self, figure):
        if figure is self.detailsFigure:
            left, right, top, bottom = 58, 12, 38, BOTTOM_PX
        elif figure is self.timelineFigure:
            # Only tick labels below the timeline, no axis label
            left, right, top, bottom = LEFT_PX, RIGHT_PX, TOP_PX, 24
        else:
            left, right, top, bottom = LEFT_PX, RIGHT_PX, TOP_PX, BOTTOM_PX
        width, height = figure.bbox.width, figure.bbox.height
        if width <= left + right + 10 or height <= top + bottom + 10:
            return
        figure.subplots_adjust(
            left=left / width, right=1 - right / width, top=1 - top / height, bottom=bottom / height)

    def _onCanvasResize(self, figure):
        self._applyMargins(figure)
        figure.canvas.draw_idle()

    def _drawMessage(self, figure, canvas, message):
        textClr = self._prepareFigure(figure, canvas)
        ax = figure.add_subplot(111)
        ax.set_axis_off()
        if message:
            ax.text(0.5, 0.5, message, ha='center', va='center', color=textClr, transform=ax.transAxes)
        canvas.draw()

    def draw(self):
        self.drawTimeline()
        self.drawResults()
        self.drawDetails()

    def drawTimeline(self):
        figure, canvas = self.timelineFigure, self.timelineCanvas
        if self.rackData is None or not self.rackData.modules:
            self.timelineAx = None
            if self.rackData is not None:
                message = _t('No modules in this rack')
            else:
                message = self.emptyMessage or _t('No fit selected')
            self._drawMessage(figure, canvas, message)
            return
        textClr = self._prepareFigure(figure, canvas)
        ax = self.timelineAx = figure.add_subplot(111)
        self._themeAxes(ax, textClr)
        modules = self.rackData.modules
        state = self.rackState()
        for pos, cycles in enumerate(state.cycles):
            blocks = [c for c in cycles if not c.reload]
            reloads = [c for c in cycles if c.reload]
            if blocks:
                ax.broken_barh(
                    [(c.start, c.length) for c in blocks], (pos - 0.38, 0.76),
                    facecolors=[HOT_COLOR if c.overheated else COLD_COLOR for c in blocks],
                    edgecolors='black', linewidth=0.5)
            if reloads:
                ax.broken_barh(
                    [(c.start, c.length) for c in reloads], (pos - 0.38, 0.76),
                    facecolors=RELOAD_COLOR, edgecolors=RELOAD_EDGE, linewidth=0.5, hatch='///')
        ax.set_xlim(*self._xlim())
        ax.set_ylim(len(modules) - 0.5, -0.5)
        ax.set_yticks(range(len(modules)))
        ax.set_yticklabels(self._rowLabels())
        ax.set_title(_t('Module activity'), fontsize=9)
        ax.grid(True, axis='x', alpha=0.25, color=textClr)
        self._drawCursor(ax)
        self._applyMargins(figure)
        canvas.draw()

    def drawResults(self):
        figure, canvas = self.resultsFigure, self.resultsCanvas
        if self.rackData is None or not self.rackData.modules:
            self.resultsAx = None
            self._drawMessage(figure, canvas, '')
            return
        textClr = self._prepareFigure(figure, canvas)
        ax = self.resultsAx = figure.add_subplot(111)
        self._themeAxes(ax, textClr)
        modules = self.rackData.modules
        rows = len(modules) + 1
        ax.set_xlim(*self._xlim())
        ax.set_ylim(rows - 0.5, -0.5)
        ax.set_yticks(range(rows))
        ax.set_yticklabels(self._rowLabels() + [_t('Rack heat')])
        ax.set_xlabel(_t('Time (s)'), fontsize=8)
        metricLabel = dict(DISPLAY_METRICS)[self.metric()]
        ax.set_title('{} / {}'.format(metricLabel, _t('expected rack heat')), fontsize=9)
        for row in range(rows):
            ax.axhline(row + 0.45, color=textClr, alpha=0.3, linewidth=0.5)
        result = self._usableResult()
        if result is not None:
            series = list(result.metrics[self.metric()]) + [result.heatExpected]
            verts = []
            values = []
            for row, data in enumerate(series):
                if row < len(modules) and not modules[row].present:
                    continue
                for tick, value in enumerate(data):
                    if not value:
                        continue
                    base = row + 0.45
                    top = base - 0.9 * min(1.0, value)
                    verts.append(((tick - 0.5, base), (tick + 0.5, base), (tick + 0.5, top), (tick - 0.5, top)))
                    values.append(value)
            if verts:
                collection = PolyCollection(
                    np.array(verts), facecolors=VALUE_CMAP(np.clip(values, 0, 1)), edgecolors='none')
                ax.add_collection(collection)
        self._drawCursor(ax)
        self._applyMargins(figure)
        canvas.draw()

    def _drawCursor(self, ax):
        if self.cursor is not None:
            ax.axvline(self.cursor[0], color='#888888', linewidth=1, linestyle='--')

    def drawDetails(self):
        figure, canvas = self.detailsFigure, self.detailsCanvas
        result = self._usableResult()
        if self.rackData is None or not self.rackData.modules:
            self._drawMessage(figure, canvas, '')
            return
        textClr = self._prepareFigure(figure, canvas)
        ax = figure.add_subplot(111)
        self._themeAxes(ax, textClr)
        ax.set_xlim(0, 1)
        ax.set_xlabel(_t('Cumulative probability'), fontsize=8)
        ax.xaxis.set_major_formatter('{x:.0%}')
        ax.grid(True, alpha=0.25, color=textClr)
        self._applyMargins(figure)
        if self.cursor is None or result is None:
            ax.set_title(_t('Click results for details'), fontsize=9)
            ax.set_ylim(0, 1)
            canvas.draw()
            return
        tick, row = self.cursor
        tick = min(max(tick, 0), result.ticks - 1)
        modules = self.rackData.modules
        if row >= len(modules):
            points = result.heatSnapshots[tick]
            maxLevel = 1
            name = _t('Rack heat')
            ax.set_ylabel(_t('Rack heat'), fontsize=8)
            ax.yaxis.set_major_formatter('{x:.0%}')
            ax.set_ylim(0, 1.02)
        else:
            points = result.damageSnapshots[row][tick]
            if points is None:
                ax.set_title(_t('Empty slot'), fontsize=9)
                canvas.draw()
                return
            maxLevel = modules[row].hp
            name = modules[row].name
            ax.set_ylabel(_t('Heat damage (HP)'), fontsize=8)
            ax.set_ylim(0, maxLevel * 1.02)
        # Quantile function: x is how unlucky you are, y how much damage (or heat) you end up with
        xs = [0]
        ys = []
        cumulative = 0
        for level, prob in points:
            ys.append(level)
            cumulative += prob
            xs.append(cumulative)
        if ys:
            ax.stairs(ys, xs, color=HOT_COLOR, linewidth=1.5, baseline=None)
        expected = sum(l * p for l, p in points)
        if row >= len(modules):
            summary = '{}: {:.1%}'.format(_t('Expected'), expected)
        else:
            burnout = sum(p for l, p in points if l >= maxLevel)
            noDamage = sum(p for l, p in points if l == 0)
            summary = '{}: {:.1f} HP\n{}: {:.1%}\n{}: {:.1%}'.format(
                _t('Expected'), expected, _t('Burnout'), burnout, _t('No damage'), noDamage)
        if len(name) > 30:
            name = name[:29] + '…'
        ax.set_title('t = {} s\n{}'.format(tick, name), fontsize=9)
        ax.text(0.03, 0.97, summary, transform=ax.transAxes, va='top', fontsize=8, color=textClr)
        canvas.draw()

    # Matplotlib events

    def _rowAt(self, ydata, rows):
        if ydata is None:
            return None
        row = int(round(ydata))
        if 0 <= row < rows:
            return row
        return None

    def _cycleAt(self, event):
        state = self.rackState()
        pos = self._rowAt(event.ydata, len(self.rackData.modules))
        if pos is None or event.xdata is None:
            return None, None
        for idx, cycle in enumerate(state.cycles[pos]):
            if cycle.start <= event.xdata <= cycle.end:
                return pos, idx
        return pos, None

    def _cycleModule(self, pos):
        """Rack module working directly on the stored schedule, for the editing helpers."""
        cycleModule = copy.copy(self.rackData.modules[pos])
        cycleModule.cycles = self.rackState().cycles[pos]
        return cycleModule

    def OnTimelinePress(self, event):
        if self.rackData is None or event.inaxes is not self.timelineAx or self.timelineAx is None:
            return
        if event.button == 2:
            self._startPan(event)
            return
        pos, idx = self._cycleAt(event)
        if idx is None:
            return
        cycle = self.rackState().cycles[pos][idx]
        if cycle.reload:
            return
        if event.button == 3:
            if toggleCycle(self._cycleModule(pos), idx):
                self.drawTimeline()
                self.runSimulation()
        elif event.button == 1:
            self.dragging = (pos, idx, event.xdata - cycle.start)

    def OnTimelineMotion(self, event):
        if self.rackData is None:
            return
        if self.panning is not None:
            self._continuePan(event)
            return
        if self.dragging is not None:
            if event.xdata is None:
                return
            pos, idx, offset = self.dragging
            if moveCycle(self._cycleModule(pos), idx, event.xdata - offset):
                self.drawTimeline()
                self.scheduleSimulation()
            return
        if event.inaxes is not self.timelineAx or self.timelineAx is None:
            return
        pos, idx = self._cycleAt(event)
        if idx is None:
            self.statusLabel.SetLabel(HINT)
            return
        cycle = self.rackState().cycles[pos][idx]
        if cycle.reload:
            kind = _t('reloading')
        elif cycle.overheated:
            kind = _t('overheated cycle')
        else:
            kind = _t('cycle')
        self.statusLabel.SetLabel('{}: {} {:.2f} - {:.2f} s'.format(
            self.rackData.modules[pos].name, kind, cycle.start, cycle.end))

    def OnResultsPress(self, event):
        if self.rackData is None or event.inaxes is not self.resultsAx or self.resultsAx is None:
            return
        if event.button == 2:
            self._startPan(event)
            return
        if event.button != 1:
            return
        row = self._rowAt(event.ydata, len(self.rackData.modules) + 1)
        if row is None or event.xdata is None:
            return
        self.cursor = (int(round(event.xdata)), row)
        self.draw()

    def OnResultsMotion(self, event):
        if self.rackData is None:
            return
        if self.panning is not None:
            self._continuePan(event)
            return
        if event.inaxes is not self.resultsAx or self.resultsAx is None or self._usableResult() is None:
            return
        row = self._rowAt(event.ydata, len(self.rackData.modules) + 1)
        if row is None or event.xdata is None:
            return
        tick = min(max(int(round(event.xdata)), 0), self.result.ticks - 1)
        self.statusLabel.SetLabel(self._describeCell(tick, row))

    def OnMplRelease(self, event):
        self.panning = None
        if self.dragging is not None:
            self.dragging = None
            self.runSimulation()

    def _describeCell(self, tick, row):
        result = self.result
        modules = self.rackData.modules
        heat = result.heatExpected[tick]
        if row >= len(modules):
            return 't = {} s, {}: {:.1%}'.format(tick, _t('expected rack heat'), heat)
        module = modules[row]
        if not module.present:
            return 't = {} s'.format(tick)
        return 't = {} s, {}: {:.2f} HP {}, {:.1%} {}, {:.1%} {}; {}: {:.1%}'.format(
            tick, module.name,
            result.metrics[METRIC_EXPECTED][row][tick] * module.hp, _t('expected damage'),
            result.metrics[METRIC_BURNOUT][row][tick], _t('burnout'),
            result.metrics[METRIC_NO_DAMAGE][row][tick], _t('no damage'),
            _t('rack heat'), heat)

    # wx events

    def OnFitChanged(self, event):
        event.Skip()
        self.refreshTimer.Stop()
        self.refreshTimer.Start(REFRESH_DELAY, True)

    def OnRefreshTimer(self, event):
        self.refreshFromFit()

    def OnSimTimer(self, event):
        self.runSimulation()

    def OnRackChanged(self, event):
        self.cursor = None
        self.refreshFromFit()

    def OnModuleChecked(self, event):
        if self._fillingList or self.rackData is None:
            return
        pos = event.GetIndex()
        module = self.rackData.modules[pos]
        state = self.rackState()
        if not module.canOverheat:
            # Not overheatable: keep checkbox in sync with reality
            self._fillingList = True
            self.moduleList.CheckItem(pos, False)
            self._fillingList = False
            return
        state.overheat[pos] = self.moduleList.IsItemChecked(pos)
        self._rebuildCycles(state, positions=[pos])
        self.drawTimeline()
        self.runSimulation()

    def OnScheduleSettingChanged(self, event):
        event.Skip()
        if self.rackData is None:
            return
        if self.viewXlim is not None and self.viewXlim[1] > self.duration:
            self.viewXlim = None
        self._rebuildCycles(self.rackState())
        self.drawTimeline()
        self.scheduleSimulation()

    def OnSimSettingChanged(self, event):
        event.Skip()
        if self.rackData is not None:
            self.scheduleSimulation()

    def OnResetTimeline(self, event):
        if self.rackData is None:
            return
        state = self.rackState()
        state.overheat = list(self.rackData.overheatedInFit)
        self._rebuildCycles(state)
        self.fillModuleList()
        self.drawTimeline()
        self.runSimulation()

    def kbEvent(self, event):
        if event.GetKeyCode() == wx.WXK_ESCAPE and event.GetModifiers() == wx.MOD_NONE:
            self.Close()
            return
        event.Skip()

    def OnClose(self, event):
        self.refreshTimer.Stop()
        self.simTimer.Stop()
        self.simGeneration += 1
        self.mainFrame.Unbind(GE.FIT_CHANGED, handler=self.OnFitChanged)
        self.mainFrame.Unbind(GE.FIT_REMOVED, handler=self.OnFitChanged)
        event.Skip()


def _sysColor(which):
    return tuple(c / 255. for c in wx.SystemSettings.GetColour(which).Get()[:3])


def _fmtTime(seconds):
    if not seconds:
        return ''
    return '{:.3g} s'.format(seconds)
