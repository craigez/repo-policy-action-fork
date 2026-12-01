# Copyright (c) Qualcomm Technologies, Inc.
# SPDX-License-Identifier: BSD-3-Clause

"""Tests for config.py — config loading and validation."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, call, patch

from src.config import (
    _deep_merge,
    _fetch_json_url,
    _is_url,
    _load_config_location,
    _location_identifier,
    _resolve_parent_location,
    _validate_config,
    load_config,
)
from src.reporter import Reporter


class TestLoadConfig(unittest.TestCase):
    def setUp(self):
        self.reporter = Reporter()

    def test_loads_local_repolint_json(self, tmp_path=None):
        """load_config picks up a repolint.json at the repo root."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            config_data = {"version": 2, "rules": {}}
            config_path = Path(tmp) / "repolint.json"
            config_path.write_text(json.dumps(config_data), encoding="utf-8")

            result = load_config(
                repo_path=tmp,
                config_file=None,
                config_url="https://example.com/config.json",
                reporter=self.reporter,
            )
            self.assertIsNotNone(result)
            self.assertEqual(result["version"], 2)

    def test_loads_repo_policy_json_over_repolint(self):
        """repo-policy.json takes priority over repolint.json."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "repolint.json").write_text(
                json.dumps({"version": 2, "rules": {}, "source": "repolint"}),
                encoding="utf-8",
            )
            Path(tmp, "repo-policy.json").write_text(
                json.dumps({"version": 2, "rules": {}, "source": "policy"}),
                encoding="utf-8",
            )

            result = load_config(
                repo_path=tmp,
                config_file=None,
                config_url="https://example.com/config.json",
                reporter=self.reporter,
            )
            self.assertEqual(result["source"], "policy")

    def test_explicit_config_file_wins(self):
        """An explicit --config-file path takes top priority."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            explicit = Path(tmp) / "custom.json"
            explicit.write_text(
                json.dumps({"version": 2, "rules": {}, "source": "explicit"}),
                encoding="utf-8",
            )

            result = load_config(
                repo_path=tmp,
                config_file=str(explicit),
                config_url="https://example.com/config.json",
                reporter=self.reporter,
            )
            self.assertEqual(result["source"], "explicit")

    @patch("src.config.requests.get")
    def test_falls_back_to_url(self, mock_get):
        """Falls back to fetching config_url when no local config found."""
        import tempfile

        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "version": 2,
            "rules": {},
            "source": "url",
        }
        mock_resp.raise_for_status = MagicMock()
        mock_get.return_value = mock_resp

        with tempfile.TemporaryDirectory() as tmp:
            result = load_config(
                repo_path=tmp,
                config_file=None,
                config_url="https://example.com/config.json",
                reporter=self.reporter,
            )
            self.assertEqual(result["source"], "url")
            mock_get.assert_called_once()

    def test_invalid_json_returns_none(self):
        """Returns None when the config file contains invalid JSON."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "repolint.json").write_text(
                "not json!!", encoding="utf-8"
            )
            result = load_config(
                repo_path=tmp,
                config_file=None,
                config_url="https://example.com/config.json",
                reporter=self.reporter,
            )
            self.assertIsNone(result)

    def test_missing_rules_key_returns_none(self):
        """Returns None when the config has no 'rules' key."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "repolint.json").write_text(
                json.dumps({"version": 2}), encoding="utf-8"
            )
            result = load_config(
                repo_path=tmp,
                config_file=None,
                config_url="https://example.com/config.json",
                reporter=self.reporter,
            )
            self.assertIsNone(result)

    def test_unsupported_rule_type_does_not_fail(self):
        """Unsupported rule types are skipped, not fatal."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            config_data = {
                "version": 2,
                "rules": {
                    "some-rule": {
                        "level": "warning",
                        "rule": {"type": "license-detectable-by-licensee"},
                    }
                },
            }
            Path(tmp, "repolint.json").write_text(
                json.dumps(config_data), encoding="utf-8"
            )
            result = load_config(
                repo_path=tmp,
                config_file=None,
                config_url="https://example.com/config.json",
                reporter=self.reporter,
            )
            self.assertIsNotNone(result)


class TestConfigExtends(unittest.TestCase):
    """Tests for repolinter-compatible config inheritance."""

    def setUp(self):
        self.reporter = Reporter()

    def _load_local_config(self, root: Path):
        return load_config(
            repo_path=str(root),
            config_file=None,
            config_url="https://example.com/default.json",
            reporter=self.reporter,
        )

    def test_local_parent_rules_and_options_are_merged(self):
        """A child keeps parent rules and merges its rule override by index."""
        parent = {
            "version": 2,
            "rules": {
                "license-file-exists": {
                    "level": "error",
                    "rule": {
                        "type": "file-existence",
                        "options": {"globsAny": ["LICENSE*"]},
                    },
                },
                "source-license-headers-exist": {
                    "level": "warning",
                    "rule": {
                        "type": "file-starts-with",
                        "options": {
                            "skip-paths-matching": {
                                "patterns": [
                                    "build/",
                                    "node_modules/",
                                    "uthash.h",
                                ]
                            }
                        },
                    },
                },
            },
        }
        child = {
            "extends": "policy/default.json",
            "rules": {
                "source-license-headers-exist": {
                    "level": "error",
                    "rule": {
                        "options": {
                            "skip-paths-matching": {
                                "patterns": [
                                    "audio-route/include/audio_route.h"
                                ]
                            }
                        }
                    },
                }
            },
        }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent_path = root / "policy" / "default.json"
            parent_path.parent.mkdir()
            parent_path.write_text(json.dumps(parent), encoding="utf-8")
            (root / "repolint.json").write_text(
                json.dumps(child), encoding="utf-8"
            )

            result = self._load_local_config(root)

        self.assertEqual(result["version"], 2)
        self.assertIn("license-file-exists", result["rules"])
        override = result["rules"]["source-license-headers-exist"]
        self.assertEqual(override["level"], "error")
        self.assertEqual(override["rule"]["type"], "file-starts-with")
        self.assertEqual(
            override["rule"]["options"]["skip-paths-matching"]["patterns"],
            ["audio-route/include/audio_route.h", "node_modules/", "uthash.h"],
        )

    def test_local_relative_extends_resolves_from_declaring_config(self):
        """A nested config resolves a relative parent from its own directory."""
        root_config = {
            "extends": "configs/child.json",
            "rules": {"root-rule": {"rule": {"type": "file-existence"}}},
        }
        child_config = {
            "extends": "../shared/base.json",
            "rules": {"child-rule": {"rule": {"type": "file-existence"}}},
        }
        parent_config = {
            "version": 2,
            "rules": {"parent-rule": {"rule": {"type": "file-existence"}}},
        }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "configs").mkdir()
            (root / "shared").mkdir()
            (root / "repolint.json").write_text(
                json.dumps(root_config), encoding="utf-8"
            )
            (root / "configs" / "child.json").write_text(
                json.dumps(child_config), encoding="utf-8"
            )
            (root / "shared" / "base.json").write_text(
                json.dumps(parent_config), encoding="utf-8"
            )

            result = self._load_local_config(root)

        self.assertEqual(
            set(result["rules"]), {"parent-rule", "child-rule", "root-rule"}
        )

    @patch("src.config.requests.get")
    def test_url_relative_extends_resolves_from_declaring_url(self, mock_get):
        """A remote child resolves a relative parent URL before merging."""
        child_response = MagicMock()
        child_response.raise_for_status = MagicMock()
        child_response.json.return_value = {
            "extends": "shared/default.json",
            "rules": {"child-rule": {"rule": {"type": "file-existence"}}},
        }
        parent_response = MagicMock()
        parent_response.raise_for_status = MagicMock()
        parent_response.json.return_value = {
            "version": 2,
            "rules": {"parent-rule": {"rule": {"type": "file-existence"}}},
        }
        mock_get.side_effect = [child_response, parent_response]

        with tempfile.TemporaryDirectory() as tmp:
            result = load_config(
                repo_path=tmp,
                config_file=None,
                config_url="https://example.com/policies/current.json",
                reporter=self.reporter,
            )

        self.assertEqual(set(result["rules"]), {"parent-rule", "child-rule"})
        self.assertEqual(
            mock_get.call_args_list,
            [
                call("https://example.com/policies/current.json", timeout=30),
                call(
                    "https://example.com/policies/shared/default.json",
                    timeout=30,
                ),
            ],
        )

    def test_cyclic_extends_returns_none(self):
        """A cycle in local parents is rejected rather than recursed forever."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "repolint.json").write_text(
                json.dumps({"extends": "parent.json", "rules": {}}),
                encoding="utf-8",
            )
            (root / "parent.json").write_text(
                json.dumps({"extends": "repolint.json", "rules": {}}),
                encoding="utf-8",
            )

            result = self._load_local_config(root)

        self.assertIsNone(result)

    def test_rejects_more_than_twenty_extensions(self):
        """A chain with more than twenty parent links is rejected."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for index in range(21):
                config = {"rules": {}}
                if index < 20:
                    config["extends"] = f"config-{index + 1}.json"
                (root / f"config-{index}.json").write_text(
                    json.dumps(config), encoding="utf-8"
                )
            (root / "repolint.json").write_text(
                json.dumps({"extends": "config-0.json", "rules": {}}),
                encoding="utf-8",
            )

            result = self._load_local_config(root)

        self.assertIsNone(result)

    def test_accepts_twenty_extensions(self):
        """A chain with exactly twenty parent links resolves successfully."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for index in range(20):
                config = {"rules": {}}
                if index < 19:
                    config["extends"] = f"config-{index + 1}.json"
                else:
                    config["version"] = 2
                    config["rules"] = {
                        "parent-rule": {"rule": {"type": "file-existence"}}
                    }
                (root / f"config-{index}.json").write_text(
                    json.dumps(config), encoding="utf-8"
                )
            (root / "repolint.json").write_text(
                json.dumps({"extends": "config-0.json", "rules": {}}),
                encoding="utf-8",
            )

            result = self._load_local_config(root)

        self.assertEqual(set(result["rules"]), {"parent-rule"})


class TestConfigHelpers(unittest.TestCase):
    """Unit tests for config module helpers used by inheritance resolution."""

    def setUp(self):
        self.reporter = Reporter()

    def test_deep_merge_matches_lodash_object_and_array_behavior(self):
        """Objects merge recursively and child arrays replace by index."""
        parent = {
            "rules": {
                "header": {
                    "options": {
                        "patterns": ["build/", "node_modules/", "uthash.h"]
                    }
                }
            }
        }
        child = {
            "rules": {
                "header": {
                    "options": {"patterns": ["generated/"]},
                    "level": "error",
                }
            }
        }

        result = _deep_merge(parent, child)

        self.assertEqual(
            result["rules"]["header"]["options"]["patterns"],
            ["generated/", "node_modules/", "uthash.h"],
        )
        self.assertEqual(result["rules"]["header"]["level"], "error")
        self.assertEqual(
            parent["rules"]["header"]["options"]["patterns"],
            ["build/", "node_modules/", "uthash.h"],
        )

    def test_url_and_parent_location_helpers(self):
        """Only HTTP(S) URLs are remote config locations and parents resolve."""
        with tempfile.TemporaryDirectory() as tmp:
            child_path = Path(tmp) / "configs" / "child.json"
            self.assertFalse(_is_url(child_path))
            self.assertFalse(_is_url("relative/default.json"))
            self.assertFalse(_is_url("file:///tmp/default.json"))
            self.assertTrue(_is_url("https://example.com/default.json"))
            self.assertEqual(
                _location_identifier(child_path), str(child_path.resolve())
            )
            self.assertEqual(
                _resolve_parent_location(child_path, "../base.json"),
                (Path(tmp) / "base.json").resolve(),
            )

        url = "https://example.com/policies/current.json"
        self.assertEqual(_location_identifier(url), url)
        self.assertEqual(
            _resolve_parent_location(url, "shared/default.json"),
            "https://example.com/policies/shared/default.json",
        )
        self.assertEqual(
            _resolve_parent_location(url, "https://other.example/default.json"),
            "https://other.example/default.json",
        )

    def test_load_config_location_rejects_non_object_json(self):
        """Only top-level JSON objects can be used as policy configs."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text("[]", encoding="utf-8")

            result = _load_config_location(path, self.reporter)

        self.assertIsNone(result)

    @patch("src.config.requests.get")
    def test_fetch_json_url_returns_response_json(self, mock_get):
        """Remote config helper parses the JSON response after status checking."""
        response = MagicMock()
        response.json.return_value = {"version": 2, "rules": {}}
        mock_get.return_value = response

        result = _fetch_json_url(
            "https://example.com/default.json", self.reporter
        )

        self.assertEqual(result, {"version": 2, "rules": {}})
        response.raise_for_status.assert_called_once_with()
        mock_get.assert_called_once_with(
            "https://example.com/default.json", timeout=30
        )

    def test_validate_config_rejects_missing_rules(self):
        """Validation rejects an otherwise valid top-level JSON object."""
        self.assertIsNone(_validate_config({"version": 2}, self.reporter))


if __name__ == "__main__":
    unittest.main()
