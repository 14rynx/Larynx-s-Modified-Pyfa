# noinspection PyPackageRequirements
import wx

import gui.mainFrame
from eos.const import FittingSlot
from gui.bitmap_loader import BitmapLoader
from gui.contextMenu import ContextMenuSingle

_t = wx.GetTranslation


class SimulateModuleHeat(ContextMenuSingle):

    def __init__(self):
        self.mainFrame = gui.mainFrame.MainFrame.getInstance()

    def display(self, callingWindow, srcContext, mainItem):
        if srcContext != 'fittingModule' or self.mainFrame.getActiveFit() is None:
            return False
        if mainItem is None or getattr(mainItem, 'isEmpty', False):
            return False
        return mainItem.slot in (FittingSlot.HIGH, FittingSlot.MED, FittingSlot.LOW)

    def getText(self, callingWindow, itmContext, mainItem):
        return _t('Simulate Heat')

    def getBitmap(self, callingWindow, context, mainItem):
        return BitmapLoader.getBitmap('state_overheated_small', 'gui')

    def activate(self, callingWindow, fullContext, mainItem, i):
        from gui.heatSimFrame import HeatSimFrame
        HeatSimFrame.openOne(self.mainFrame, slot=mainItem.slot)


SimulateModuleHeat.register()
