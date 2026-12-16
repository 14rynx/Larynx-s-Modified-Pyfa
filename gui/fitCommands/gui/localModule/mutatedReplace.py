import wx

import eos.db
import gui.mainFrame
from gui import globalEvents as GE
from gui.fitCommands.calc.module.localReplace import CalcReplaceLocalModuleCommand
from gui.fitCommands.helpers import InternalCommandHistory, ModuleInfo, restoreRemovedDummies
from service.fit import Fit


class GuiReplaceLocalModulesWithMutatedCommand(wx.Command):
    """
    Replace modules at given positions with mutated modules (one undo step). Charge, state and spool settings
    of the replaced modules are kept where possible.

    replacements: iterable of (position, itemID, baseItemID, mutaplasmidID, mutations)
    """

    def __init__(self, fitID, replacements):
        wx.Command.__init__(self, True, 'Replace Local Modules With Mutated')
        self.internalHistory = InternalCommandHistory()
        self.fitID = fitID
        self.replacements = list(replacements)
        self.savedRemovedDummies = None

    def Do(self):
        sFit = Fit.getInstance()
        fit = sFit.getFit(self.fitID)
        results = []
        for position, itemID, baseItemID, mutaplasmidID, mutations in self.replacements:
            oldMod = fit.modules[position]
            newModInfo = ModuleInfo(
                itemID=itemID, baseItemID=baseItemID, mutaplasmidID=mutaplasmidID, mutations=dict(mutations),
                chargeID=None if oldMod.isEmpty else oldMod.chargeID,
                state=None if oldMod.isEmpty else oldMod.state,
                spoolType=None if oldMod.isEmpty else oldMod.spoolType,
                spoolAmount=None if oldMod.isEmpty else oldMod.spoolAmount)
            cmd = CalcReplaceLocalModuleCommand(
                fitID=self.fitID, position=position, newModInfo=newModInfo, unloadInvalidCharges=True)
            results.append(self.internalHistory.submit(cmd))
        success = any(results)
        eos.db.flush()
        sFit.recalc(self.fitID)
        self.savedRemovedDummies = sFit.fill(self.fitID)
        eos.db.commit()
        wx.PostEvent(gui.mainFrame.MainFrame.getInstance(), GE.FitChanged(fitIDs=(self.fitID,)))
        return success

    def Undo(self):
        sFit = Fit.getInstance()
        fit = sFit.getFit(self.fitID)
        restoreRemovedDummies(fit, self.savedRemovedDummies)
        success = self.internalHistory.undoAll()
        eos.db.flush()
        sFit.recalc(self.fitID)
        sFit.fill(self.fitID)
        eos.db.commit()
        wx.PostEvent(gui.mainFrame.MainFrame.getInstance(), GE.FitChanged(fitIDs=(self.fitID,)))
        return success
