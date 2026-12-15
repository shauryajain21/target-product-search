"""Resolved Modal resource names shared by the deployment wrappers."""

from __future__ import annotations

import os

_DEFAULTS = {
    "TPS_VOLUME": "target-poc-data",
    "TPS_APP_NAME": "target-product-search",
    "TPS_INDEX_APP": "target-product-search",
    "TPS_REFRESH_APP": "target-product-refresh",
    "TPS_KEYS_SECRET": "target-search-keys",
    "TPS_BROWSER_APP": "tps-browser",
}


def modal_names() -> dict[str, str]:
    return {name: os.environ.get(name) or default for name, default in _DEFAULTS.items()}
