"""Shared measured outdoor selection. Related: curve_learning.py, start_learning.py, departure_cooling.py."""

from math import exp, isfinite

RADII = ((1, 5), (1.5, 5), (2.5, 5), (5, 3))


def valid_outdoor(value):
    return type(value) in (float, int) and isfinite(value) and -60 <= value <= 60


def outdoor_weight(value, outdoor):
    return exp(-.5 * ((value - outdoor) / 5) ** 2)


def outdoor_neighborhood(rows, outdoor, weather, comparable=lambda row: True, identity=None, *,
                         selection=None, sparse_minimum=None):
    """Keep protection evidence even when too sparse for a statistical forecast."""
    if selection is not None:
        selection.clear()
    if not valid_outdoor(outdoor):
        return None
    measured = [(row, weather(row)) for row in rows]
    for radius, minimum in RADII:
        local = [row for row, value in measured if valid_outdoor(value) and abs(value - outdoor) <= radius]
        evidence = [row for row in local if comparable(row)]
        count = len({identity(row) for row in evidence}) if identity else len(evidence)
        if radius == RADII[-1][0] and sparse_minimum is not None:
            minimum = sparse_minimum
        if count >= minimum:
            if selection is not None:
                selection.update(outdoor_radius=radius, outdoor_selected_samples=len(local))
            return local
    return None
