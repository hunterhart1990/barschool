"""Config and environment loading."""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = PROJECT_ROOT / "config.yaml"


class ConfigError(RuntimeError):
    """Raised when config or required environment is missing or malformed."""


def load_config(path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """Load config.yaml and the .env sitting next to it.

    Environment variables already set in the process win over .env, so systemd's
    EnvironmentFile and a shell export both behave the way you'd expect.
    """
    config_path = Path(path) if path else DEFAULT_CONFIG
    if not config_path.exists():
        raise ConfigError(f"config not found: {config_path}")

    with config_path.open("r", encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh) or {}
    if not isinstance(cfg, dict):
        raise ConfigError(f"config must be a YAML mapping: {config_path}")

    load_dotenv(PROJECT_ROOT / ".env", override=False)

    cfg["_project_root"] = PROJECT_ROOT
    cfg["_config_path"] = config_path
    return cfg


def resolve_path(cfg: dict[str, Any], value: str) -> Path:
    """Resolve a config path relative to the project root."""
    p = Path(value)
    return p if p.is_absolute() else cfg["_project_root"] / p


def require_env(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        raise ConfigError(
            f"{name} is not set. Add it to {PROJECT_ROOT / '.env'} "
            f"(see .env.example)."
        )
    return val


def setup_logging(verbose: bool = False) -> logging.Logger:
    """Log to stderr; journald captures it under systemd."""
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stderr,
    )
    # feedparser and httpx are chatty at DEBUG and add nothing here.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    return logging.getLogger("brand-watch")


def get(cfg: dict[str, Any], dotted: str, default: Any = None) -> Any:
    """Fetch a nested config value: get(cfg, 'limits.max_age_days', 7)."""
    node: Any = cfg
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return node
