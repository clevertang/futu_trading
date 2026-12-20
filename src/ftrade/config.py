"""配置加载。"""

from __future__ import annotations

import datetime as dt
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG_NAMES = ("config.yaml", "config.yml", "config.example.yaml")

# Futu's hard ceiling for one history query.
MAX_WINDOW_DAYS = 90

log = logging.getLogger(__name__)


class ConfigError(ValueError):
    """A config value that would make the tool misbehave rather than fail."""


def project_root() -> Path:
    """The repo root in a source checkout, else the current directory.

    An installed wheel lives in site-packages, where parents[2] is not a
    place to look for config.yaml or to create data/.
    """
    repo = Path(__file__).resolve().parents[2]
    return repo if (repo / "pyproject.toml").exists() else Path.cwd()


@dataclass
class FutuConfig:
    host: str = "127.0.0.1"
    port: int = 11111
    security_firm: str = "FUTUSECURITIES"
    markets: list[str] = field(default_factory=lambda: ["HK", "US"])
    trd_env: str = "REAL"


@dataclass
class StorageConfig:
    db_path: str = "data/ftrade.db"


@dataclass
class SyncConfig:
    deals_start: str = "2020-01-01"
    window_days: int = 90
    kline_lookback_days: int = 2200


@dataclass
class AnalysisConfig:
    base_currency: str = "HKD"
    fx_rates: dict[str, float] = field(default_factory=dict)
    concentration_warn: float = 0.25
    # Corporate actions cannot be detected from the deal feed; they are declared.
    corporate_actions: list = field(default_factory=list)
    risk_free_rate: float = 0.03
    # A personal plan tracked as a fact, not enforced: e.g. "switch to QQQ once
    # net assets reach 50,000 USD". None disables the tracker.
    net_asset_milestone: dict | None = None
    # Per-symbol margin rates copied from the broker's app (Futu's API only
    # gives account totals): {"US.TQQQ": {"initial": 0.5, "maintenance": 0.45,
    # "beta": 3}}. Empty disables the per-symbol model.
    margin_rates: dict = field(default_factory=dict)
    # Alert when the index fall to a call is at or below `trigger`, with the
    # sell-down that restores `target`: {"trigger": 0.03, "target": 0.05,
    # "email_to": ..., "smtp_user": ..., "keychain_service": "tangxin-client"}.
    # Empty disables it. Needs margin_rates.
    margin_alert: dict = field(default_factory=dict)
    # Market-state leverage rule (analysis/leverage.py): target index beta from
    # the signal's 200-day average and realized volatility, mailed through the
    # margin_alert mail settings. Keys override leverage.DEFAULTS; empty disables.
    leverage_rule: dict = field(default_factory=dict)


@dataclass
class WebConfig:
    host: str = "127.0.0.1"
    port: int = 8765


@dataclass
class Config:
    futu: FutuConfig = field(default_factory=FutuConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    sync: SyncConfig = field(default_factory=SyncConfig)
    analysis: AnalysisConfig = field(default_factory=AnalysisConfig)
    web: WebConfig = field(default_factory=WebConfig)
    root: Path = field(default_factory=project_root)

    @property
    def db_path(self) -> Path:
        p = Path(self.storage.db_path)
        return p if p.is_absolute() else self.root / p


def _section(raw: dict[str, Any], key: str, cls):
    data = raw.get(key) or {}
    known = {f for f in cls.__dataclass_fields__}
    # A misplaced or misspelled key would otherwise fall back to the default
    # without a word -- e.g. margin_rates nested under web: instead of analysis:.
    for k in sorted(set(data) - known):
        log.warning("配置项 %s.%s 不认识，已忽略", key, k)
    # YAML reads an unquoted 2020-01-01 as a date; every consumer wants text.
    return cls(
        **{k: v.isoformat() if isinstance(v, dt.date) else v for k, v in data.items() if k in known}
    )


def _validate(cfg: Config) -> None:
    days = cfg.sync.window_days
    if not isinstance(days, int) or not 1 <= days <= MAX_WINDOW_DAYS:
        raise ConfigError(f"sync.window_days 必须在 1..{MAX_WINDOW_DAYS} 之间，当前为 {days!r}")


def load_config(path: str | os.PathLike[str] | None = None) -> Config:
    root = project_root()
    if path is not None:
        cfg_path = Path(path)
    else:
        cfg_path = next(
            (root / name for name in DEFAULT_CONFIG_NAMES if (root / name).exists()),
            root / "config.example.yaml",
        )
    raw: dict[str, Any] = {}
    if cfg_path.exists():
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}

    cfg = Config(
        futu=_section(raw, "futu", FutuConfig),
        storage=_section(raw, "storage", StorageConfig),
        sync=_section(raw, "sync", SyncConfig),
        analysis=_section(raw, "analysis", AnalysisConfig),
        web=_section(raw, "web", WebConfig),
        # Relative paths in a config file mean relative to that file.
        root=cfg_path.resolve().parent if path is not None else root,
    )
    _validate(cfg)
    return cfg
