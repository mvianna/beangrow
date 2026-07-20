#!/usr/bin/env python3
"""Functions to classify commodities into groups."""

from __future__ import annotations
from typing import Dict, Set
import re
import logging

from beangrow.config_new import (
    DEFAULT_ASSET_CLASS_PATTERNS,
    DEFAULT_TICKER_UNDERLYING_PATTERNS,
)


def get_underlying(
    ticker: str,
    underlying_patterns: Dict[str, str] | None = None,
) -> str:
    """
    Get the underlying of a ticker using configurable regex patterns.

    The first matching pattern wins. If the regex contains a capture group, the
    first group is used; otherwise the full match is used. The resulting leading
    letters then drop the final character to approximate the current derivative
    underlying extraction rule.
    Examples:
        PETRE324W3 -> PETR
        GGBRR200 -> GGBR
        ITOT -> ITO
    """
    patterns = underlying_patterns or DEFAULT_TICKER_UNDERLYING_PATTERNS
    for pattern in patterns.values():
        match = re.search(pattern, ticker)
        if not match:
            continue
        letters = match.group(1) if match.lastindex else match.group(0)
        if len(letters) > 1:
            return letters[:-1]
        return letters
    return ticker


def get_asset_class(
    ticker: str,
    valid_classes: Set[str],
    asset_class_patterns: Dict[str, Dict[str, str]] | None = None,
) -> str:
    """
    Get the asset class of a ticker using configurable regex patterns.

    Classes are evaluated in declaration order and the first matching class wins.
    """
    pattern_groups = asset_class_patterns or DEFAULT_ASSET_CLASS_PATTERNS
    asset_class = "stocks"
    for class_name, patterns in pattern_groups.items():
        if any(re.search(pattern, ticker) for pattern in patterns.values()):
            asset_class = class_name
            break

    # Fallback to first valid class if we got something invalid
    if asset_class not in valid_classes:
        logging.warning(f"Invalid asset class '{asset_class}' for ticker {ticker}, using 'stocks'")
        asset_class = "stocks"

    return asset_class
