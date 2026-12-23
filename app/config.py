import os
from functools import lru_cache

import yaml

from .settings import BASE_DIR

CONFIG_PATH = os.getenv("STORES_CONFIG", "config/stores.yaml")
if not os.path.isabs(CONFIG_PATH):
    CONFIG_PATH = os.path.join(BASE_DIR, CONFIG_PATH)


@lru_cache
def load_stores() -> dict:
    with open(CONFIG_PATH, encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    return {s["id"]: s for s in data.get("stores") or []}


def resolve_healtence_store(to_email: str | None = None) -> dict:
    """The app serves one store, so every address resolves to it."""
    return load_stores()["healtence"]
