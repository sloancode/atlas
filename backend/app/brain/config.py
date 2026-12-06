"""Settings for the Trading Brain, read from environment variables (no secrets here).

ATLAS_BRAIN_DB     path of the SQLite file (default: <ATLAS_STATE_DIR>/brain.db)
ATLAS_STATE_DIR    the bot's state folder (default: ~/.cache/atlas/state)
ATLAS_VAULT_DIR    the Obsidian vault clone; notes go in its Trading-Brain/ folder
ATLAS_BRAIN_MODE   research (default) or paper. "live" is refused on purpose.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

VAULT_SUBDIR = "Trading-Brain"


class Mode(StrEnum):
    RESEARCH = "research"  # research and reports only; no trades of any kind
    PAPER = "paper"  # also tracks simulated trades in the database (never sends orders)
    LIVE = "live"  # designed for later, never enabled in this project


class ModeError(RuntimeError):
    pass


def state_dir() -> Path:
    raw = os.environ.get("ATLAS_STATE_DIR", "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".cache" / "atlas" / "state"


def parse_mode(raw: str | None) -> Mode:
    value = (raw or "").strip().lower() or Mode.RESEARCH.value
    try:
        mode = Mode(value)
    except ValueError:
        raise ModeError(f"Unknown ATLAS_BRAIN_MODE {value!r}: use research or paper.") from None
    if mode is Mode.LIVE:
        raise ModeError("Live mode is disabled: the Trading Brain never trades real money.")
    return mode


@dataclass(frozen=True)
class BrainConfig:
    db_path: Path
    vault_dir: Path | None  # the Trading-Brain folder inside the vault, or None
    mode: Mode = Mode.RESEARCH

    @classmethod
    def from_env(cls) -> BrainConfig:
        raw_db = os.environ.get("ATLAS_BRAIN_DB", "").strip()
        db = Path(raw_db).expanduser() if raw_db else state_dir() / "brain.db"
        raw_vault = os.environ.get("ATLAS_VAULT_DIR", "").strip()
        vault = Path(raw_vault).expanduser() / VAULT_SUBDIR if raw_vault else None
        return cls(db_path=db, vault_dir=vault, mode=parse_mode(os.environ.get("ATLAS_BRAIN_MODE")))

    def require(self, needed: Mode) -> None:
        """Raise unless the current mode allows `needed` (research < paper; live never)."""
        if needed is Mode.LIVE:
            raise ModeError("Live execution is not available in this project.")
        if needed is Mode.PAPER and self.mode is not Mode.PAPER:
            raise ModeError("Simulated paper trades need ATLAS_BRAIN_MODE=paper.")
