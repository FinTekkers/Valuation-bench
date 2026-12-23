"""Template modules register themselves on import (core.register)."""
from importlib import import_module

MODULES = ("bonds", "bonds_hard", "chained", "equities", "rates_fx", "options", "soma_analyst", "desk_analyst",
           "t1_switch_analyst", "split_analyst", "regime_analyst", "fed_pnl_analyst")


def load_all() -> None:
    for m in MODULES:
        try:
            import_module(f"{__name__}.{m}")
        except ModuleNotFoundError as exc:  # an area not built yet
            if exc.name != f"{__name__}.{m}":
                raise
