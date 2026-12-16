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


import math


class DiscreteChance:
    """
    Probability distribution of one discrete random variable, stored as {level: probability}.

    Port of DiscreteChance from 14rynx/heat_simulator. Levels are capped at maxLevel, so everything at or
    above it is lumped together (e.g. a module that took 40+ damage is burnt, no matter by how much).

    Differences to the original:
    - points whose probability is exactly zero are not kept. The original kept them, which made "max level"
      report impossible levels and made the rack heat distribution hit the discretization limit earlier;
    - scaling merges levels which happen to collapse onto the same float instead of dropping one of them;
    - discretization keeps the expected value (see discretize).
    """

    __slots__ = ('points', 'maxLevel')

    def __init__(self, maxLevel=40, points=None):
        self.maxLevel = maxLevel
        self.points = {0: 1.0} if points is None else points

    def copy(self):
        return DiscreteChance(maxLevel=self.maxLevel, points=dict(self.points))

    def add(self, chance, amount):
        """With probability `chance`, raise the level by `amount` (capped at maxLevel)."""
        if chance <= 0 or amount == 0:
            return
        chance = min(chance, 1.0)
        keep = 1 - chance
        cap = self.maxLevel
        newPoints = {}
        for level, prob in self.points.items():
            if keep > 0:
                newPoints[level] = newPoints.get(level, 0) + prob * keep
            switched = min(level + amount, cap)
            newPoints[switched] = newPoints.get(switched, 0) + prob * chance
        self.points = newPoints

    def scaled(self, factor):
        """Return new distribution with every level multiplied by factor."""
        newPoints = {}
        for level, prob in self.points.items():
            newLevel = level * factor
            newPoints[newLevel] = newPoints.get(newLevel, 0) + prob
        return DiscreteChance(maxLevel=self.maxLevel, points=newPoints)

    def convolved(self, other):
        """Return distribution of the sum of two independent variables (capped at maxLevel)."""
        # Adding a constant is the overwhelmingly common case (no module can burn yet), keep it cheap
        if len(other.points) == 1:
            (otherLevel, otherProb), = other.points.items()
            if otherProb == 1:
                cap = self.maxLevel
                newPoints = {}
                for level, prob in self.points.items():
                    newLevel = min(level + otherLevel, cap)
                    newPoints[newLevel] = newPoints.get(newLevel, 0) + prob
                return DiscreteChance(maxLevel=self.maxLevel, points=newPoints)
        cap = self.maxLevel
        newPoints = {}
        otherItems = list(other.points.items())
        for level, prob in self.points.items():
            for otherLevel, otherProb in otherItems:
                newLevel = min(level + otherLevel, cap)
                newPoints[newLevel] = newPoints.get(newLevel, 0) + prob * otherProb
        return DiscreteChance(maxLevel=self.maxLevel, points=newPoints)

    def discretize(self, digits):
        """
        Put all levels onto a grid with 10^-digits spacing. Unlike the original (which rounded each level), the
        probability of a level is split between its two neighbouring grid points such that the expected value
        is kept exactly. Damage chances only depend on the expected rack heat, so this removes nearly all of
        the error discretization used to introduce (checked against a 6-digit reference: ~1e-7 vs ~1e-3).
        """
        scale = 10 ** digits
        newPoints = {}
        for level, prob in self.points.items():
            x = level * scale
            lo = math.floor(x)
            frac = x - lo
            loLevel = lo / scale
            if frac <= 1e-12:
                newPoints[loLevel] = newPoints.get(loLevel, 0) + prob
                continue
            hiLevel = (lo + 1) / scale
            newPoints[loLevel] = newPoints.get(loLevel, 0) + prob * (1 - frac)
            newPoints[hiLevel] = newPoints.get(hiLevel, 0) + prob * frac
        self.points = newPoints

    def chanceUnder(self, level):
        """Probability that the variable is below level."""
        return sum(p for l, p in self.points.items() if l < level)

    def chanceOver(self, level):
        """Probability that the variable is at or above level."""
        return sum(p for l, p in self.points.items() if l >= level)

    def chanceAt(self, level):
        return self.points.get(level, 0)

    def expected(self):
        return sum(l * p for l, p in self.points.items())

    def maxPossible(self):
        """Highest level which has non-zero probability."""
        return max((l for l, p in self.points.items() if p > 0), default=0)

    def sortedPoints(self):
        return sorted(self.points.items())

    def __len__(self):
        return len(self.points)

    def __repr__(self):
        return 'DiscreteChance(maxLevel={}, points={})'.format(self.maxLevel, len(self.points))
