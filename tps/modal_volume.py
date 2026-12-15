"""Helpers for serving data from Modal volumes."""

import logging
from typing import Any

logger = logging.getLogger(__name__)


def reload_volume(volume: Any) -> bool:
    try:
        volume.reload()
    except RuntimeError as error:
        logger.warning("Catalog volume reload failed; continuing with loaded index: %s", error)
        return False
    return True
