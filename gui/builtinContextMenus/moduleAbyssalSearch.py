# noinspection PyPackageRequirements
import wx

import gui.mainFrame
from gui.contextMenu import ContextMenuCombined
from service.abyssalSearch import abyssalTypeFor
from service.fit import Fit

_t = wx.GetTranslation


class SearchAbyssalReplacements(ContextMenuCombined):
    """Opens abyssal module search for the clicked module, or all selected modules if it is part of selection."""

    def __init__(self):
        self.mainFrame = gui.mainFrame.MainFrame.getInstance()

    def _targets(self, mainItem, selection):
        fitID = self.mainFrame.getActiveFit()
        fit = Fit.getInstance().getFit(fitID)
        if fit is None:
            return []
        mods = [m for m in (selection or ()) if m is not None]
        if mainItem not in mods:
            mods = [mainItem]
        positions = []
        for mod in mods:
            if getattr(mod, 'isEmpty', True) or abyssalTypeFor(mod) is None:
                continue
            if mod in fit.modules:
                positions.append(fit.modules.index(mod))
        return sorted(set(positions))

    def display(self, callingWindow, srcContext, mainItem, selection):
        if srcContext != 'fittingModule' or self.mainFrame.getActiveFit() is None:
            return False
        if mainItem is None or getattr(mainItem, 'isEmpty', False):
            return False
        return abyssalTypeFor(mainItem) is not None

    def getText(self, callingWindow, itmContext, mainItem, selection):
        count = len(self._targets(mainItem, selection))
        if count > 1:
            return _t('Search Abyssal Replacements ({})...').format(count)
        return _t('Search Abyssal Replacement...')

    def activate(self, callingWindow, fullContext, mainItem, selection, i):
        from gui.abyssalSearchFrame import AbyssalSearchFrame
        positions = self._targets(mainItem, selection)
        if positions:
            AbyssalSearchFrame.openFor(self.mainFrame, self.mainFrame.getActiveFit(), positions)


SearchAbyssalReplacements.register()
