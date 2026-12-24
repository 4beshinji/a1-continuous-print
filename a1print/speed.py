"""Explicit printer speed modes; prepared G-code stays unchanged."""

from __future__ import annotations


SPEED_LEVELS = {50: 1, 100: 2, 124: 3, 166: 4}


def speed_level(percent: int) -> int:
    """Map Silent, Standard, Sport and Ludicrous to Studio's mode levels."""
    if type(percent) is not int or percent not in SPEED_LEVELS:
        raise ValueError("print speed must be 50, 100, 124 or 166 percent")
    return SPEED_LEVELS[percent]
