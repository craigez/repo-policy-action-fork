# Copyright (c) Qualcomm Technologies, Inc.
# SPDX-License-Identifier: BSD-3-Clause

"""Config loading for repo-policy-action.

Resolves the policy config in priority order:
  1. Explicit --config-file argument
  2. repo-policy.json at the repo root (future v2 format)
  3. repolint.json at the repo root (backwards-compatible override)
  4. URL from --config-url (the Qualcomm org default config)

Parses a strict subset of the repolint.json v2 schema — only the rule
types present in the Qualcomm default config. Unsupported rule types
are skipped with a warning rather than causing a failure.
"""

from __future__ import annotations

import json
import logging
from copy import deepcopy
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import requests

from reporter import Reporter

logger = logging.getLogger(__name__)

_MAX_EXTENDS_DEPTH = 20

# Rule types this action knows how to execute. Any other type found in
# the config is skipped with a warning.
SUPPORTED_RULE_TYPES = frozenset(
    {
        "file-existence",
        "file-starts-with",
        "file-contents",
        "no-file-type-exists",
        "file-type-exclusion",
        "directory-existence",
    }
)


def load_config(
    repo_path: str,
    config_file: str | None,
    config_url: str,
    reporter: Reporter,
) -> dict[str, Any] | None:
    """Load and validate the policy config.

    Args:
        repo_path: Absolute path to the repository root.
        config_file: Explicit path to a config file, or None.
        config_url: Fallback URL to fetch config from.
        reporter: Reporter instance for emitting warnings.

    Returns:
        Parsed config dict, or None if loading failed.
    """
    raw = _resolve_config(repo_path, config_file, config_url, reporter)
    if raw is None:
        return None
    return _validate_config(raw, reporter)


def _resolve_config(
    repo_path: str,
    config_file: str | None,
    config_url: str,
    reporter: Reporter,
) -> dict[str, Any] | None:
    """Return the raw parsed JSON config from the highest-priority source."""
    if config_file:
        path = Path(config_file)
        logger.info("Using explicit config file: %s", path)
        return _load_config_location(path, reporter)

    root = Path(repo_path)

    for candidate in ("repo-policy.json", "repolint.json"):
        candidate_path = root / candidate
        if candidate_path.exists():
            logger.info("Using local config: %s", candidate_path)
            return _load_config_location(candidate_path, reporter)

    logger.info("No local config found; fetching from %s", config_url)
    return _load_config_location(config_url, reporter)


def _load_config_location(
    location: Path | str,
    reporter: Reporter,
    processed: tuple[str, ...] = (),
) -> dict[str, Any] | None:
    """Load a config and recursively resolve any parent rulesets.

    Args:
        location: Absolute or relative filesystem path, or HTTP(S) URL.
        reporter: Reporter instance for emitting errors.
        processed: Canonical locations in the current inheritance chain.

    Returns:
        The fully resolved config, or None when a source cannot be loaded.
    """
    identifier = _location_identifier(location)
    if identifier in processed:
        reporter.error(f"Config extends cycle detected at: {identifier}")
        return None

    if _is_url(location):
        raw = _fetch_json_url(location, reporter)
    else:
        raw = _load_json_file(Path(location), reporter)
    if not isinstance(raw, dict):
        if raw is not None:
            reporter.error(f"Config must contain a JSON object: {identifier}")
        return None

    extends = raw.get("extends")
    if extends is None:
        return raw
    if not isinstance(extends, str) or not extends:
        reporter.error("Config 'extends' must be a non-empty string.")
        return None
    if len(processed) >= _MAX_EXTENDS_DEPTH:
        reporter.error(
            f"Config extends chain exceeds {_MAX_EXTENDS_DEPTH} parent configs."
        )
        return None

    parent_location = _resolve_parent_location(location, extends)
    parent = _load_config_location(
        parent_location,
        reporter,
        processed=(*processed, identifier),
    )
    return _deep_merge(parent, raw) if parent is not None else None


def _is_url(location: Path | str) -> bool:
    """Return whether a config location is an absolute HTTP(S) URL."""
    if not isinstance(location, str):
        return False
    parsed = urlparse(location)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _location_identifier(location: Path | str) -> str:
    """Return a canonical identifier suitable for cycle detection."""
    if _is_url(location):
        return location
    return str(Path(location).resolve())


def _resolve_parent_location(location: Path | str, extends: str) -> Path | str:
    """Resolve an extends value relative to the config that declares it."""
    if _is_url(extends):
        return extends
    if _is_url(location):
        return urljoin(location, extends)
    return (Path(location).parent / extends).resolve()


def _deep_merge(parent: Any, child: Any) -> Any:
    """Merge child config data over parent data using lodash merge semantics.

    Objects merge recursively. Arrays merge by index so an entry at a child
    index replaces the corresponding parent entry while later parent entries
    remain. This matches repolinter's use of ``lodash.merge``.
    """
    if isinstance(parent, dict) and isinstance(child, dict):
        merged = deepcopy(parent)
        for key, child_value in child.items():
            if key in merged:
                merged[key] = _deep_merge(merged[key], child_value)
            else:
                merged[key] = deepcopy(child_value)
        return merged

    if isinstance(parent, list) and isinstance(child, list):
        merged = deepcopy(parent)
        for index, child_value in enumerate(child):
            if index < len(merged):
                merged[index] = _deep_merge(merged[index], child_value)
            else:
                merged.append(deepcopy(child_value))
        return merged

    return deepcopy(child)


def _load_json_file(path: Path, reporter: Reporter) -> dict[str, Any] | None:
    """Parse a JSON file and return its contents.

    Args:
        path: Path to the JSON file.
        reporter: Reporter instance for emitting errors.

    Returns:
        Parsed dict, or None on failure.
    """
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        reporter.error(f"Config file not found: {path}")
        return None
    except json.JSONDecodeError as exc:
        reporter.error(f"Config file is not valid JSON ({path}): {exc}")
        return None


def _fetch_json_url(url: str, reporter: Reporter) -> dict[str, Any] | None:
    """Fetch and parse a JSON config from a URL.

    Args:
        url: URL to fetch.
        reporter: Reporter instance for emitting errors.

    Returns:
        Parsed dict, or None on failure.
    """
    try:
        response = requests.get(url, timeout=30)
        response.raise_for_status()
        return response.json()
    except requests.RequestException as exc:
        reporter.error(f"Failed to fetch config from {url}: {exc}")
        return None
    except json.JSONDecodeError as exc:
        reporter.error(f"Config fetched from {url} is not valid JSON: {exc}")
        return None


def _validate_config(
    raw: dict[str, Any], reporter: Reporter
) -> dict[str, Any] | None:
    """Validate top-level config structure and warn on unsupported rules.

    Args:
        raw: Parsed config dict.
        reporter: Reporter instance for emitting warnings.

    Returns:
        The config dict (possibly with unsupported rules noted), or None
        if the config is structurally invalid.
    """
    if "rules" not in raw:
        reporter.error("Config is missing the required 'rules' key.")
        return None

    for rule_name, rule_def in raw["rules"].items():
        rule_type = rule_def.get("rule", {}).get("type", "")
        if rule_type and rule_type not in SUPPORTED_RULE_TYPES:
            logger.warning(
                "Rule '%s' uses unsupported type '%s' — skipping.",
                rule_name,
                rule_type,
            )

    return raw
