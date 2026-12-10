#!/usr/bin/env python3
"""
Tests for: scripts.cache

Coverage scope:
    - ``github_cache_scope`` — resolves an inventory ``repo`` value to
      the ``owner/name`` cache scope mathlib's shared Azure cache uses,
      or ``None`` for repositories that cannot share cache.
    - ``cache_env`` — builds the subprocess environment for hopscotch /
      lake invocations: pins ``MATHLIB_CACHE_DIR`` to a deterministic
      location and strips the CI-secret denylist.
    - ``warm_downstream_cache`` — best-effort ``lake cache get`` warmup
      that runs before validation, scoped to the downstream's GitHub
      repo when one is available.

Out of scope:
    - ``mathlib`` cache writes (the warming pipeline lives in
      ``warm-mathlib-cache.yml`` and is not exercised here).
    - The ``elan`` toolchain itself; tests assert the command line that
      would be executed without actually invoking elan/lake.

Why this matters
----------------
The cache helpers are the in-process layer of the project's secret-
stripping invariant: any job that runs hopscotch (or ``lake build``)
must have no *privilege-bearing* CI secrets in its subprocess
environment.  The job boundary is the *primary* guarantee;
``cache_env``'s denylist is the secondary, in-process layer that
catches accidental forwarding.

``GITHUB_TOKEN`` is intentionally exempt from the denylist — hopscotch
needs it for authenticated GitHub API calls and strips it from each
child it spawns (``Hopscotch.secretScrubEnv``).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts.cache import cache_env, github_cache_scope, warm_downstream_cache
from scripts.models import DownstreamConfig


class TestMathlibCacheShim:
    """Check cache selection at the Elan command boundary used by Hopscotch."""

    @pytest.mark.parametrize(
        "published, supports_native, update_status, expected_calls",
        [
            (True, True, 0, ["update", "native"]),
            (False, True, 0, ["update", "native", "legacy"]),
            (False, False, 0, ["update", "legacy"]),
            (True, True, 9, ["update"]),
        ],
    )
    def test_mathlib_update(
        self, tmp_path, published, supports_native, update_status, expected_calls
    ) -> None:
        """Scenario: fetch after updating the pin, with legacy fallback on a miss."""
        fake_elan = tmp_path / "real-elan"
        fake_elan.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\n"
            "from pathlib import Path\n"
            "if sys.argv[4] == 'update':\n"
            "    assert os.environ['MATHLIB_NO_CACHE_ON_UPDATE'] == '1'\n"
            "    print('update')\n"
            "    Path('lean-toolchain').write_text('new-toolchain\\n')\n"
            f"    sys.exit({update_status})\n"
            "assert sys.argv[2] == 'new-toolchain'\n"
            "if sys.argv[7:] == ['--lake-cache', 'Mathlib']:\n"
            "    print('native')\n"
            f"    sys.exit({int(not published)})\n"
            "assert sys.argv[7:] == [] and not os.environ['MATHLIB_USE_LAKE_CACHE']\n"
            "print('legacy')\n"
        )
        fake_elan.chmod(0o755)
        (tmp_path / "lean-toolchain").write_text("old-toolchain\n")
        (tmp_path / "lake-manifest.json").write_text(json.dumps({
            "packagesDir": "custom-packages",
            "packages": [{"name": "mathlib", "type": "git"}],
        }))
        if supports_native:
            cache_dir = tmp_path / "custom-packages/mathlib/Cache"
            cache_dir.mkdir(parents=True)
            (cache_dir / "Lake.lean").touch()

        shim = Path(__file__).parent / "with-mathlib-cache" / "elan"
        result = subprocess.run(
            [sys.executable, str(shim), "run", "old-toolchain", "lake", "update",
             "leanprover-community/mathlib"],
            cwd=tmp_path,
            env=os.environ | {
                "HOPSCOTCH_REAL_ELAN": str(fake_elan),
                "MATHLIB_NO_CACHE_ON_UPDATE": "",
                "MATHLIB_USE_LAKE_CACHE": "1",
                "LAKE_NO_CACHE": "0",
                "LAKE_ARTIFACT_CACHE": "1",
                "LAKE_CACHE_DIR": str(tmp_path / "cache"),
            },
            capture_output=True,
            text=True,
        )

        assert result.returncode == update_status, result.stderr
        calls = [line for line in result.stdout.splitlines() if line in {"update", "native", "legacy"}]
        assert calls == expected_calls


class TestGitHubCacheScope:
    """Resolve the cache scope mathlib-compatible projects use."""

    def test_owner_name_shorthand_is_supported(self) -> None:
        """``owner/name`` shorthand maps directly to itself as the cache scope.

        The shared Azure cache is keyed by GitHub ``owner/name``, so any
        downstream that reads/writes through ``lake cache get`` must use
        that exact form.
        """
        # Arrange / Act
        scope = github_cache_scope("leanprover-community/physlib")

        # Assert
        assert "leanprover-community/physlib" == scope

    def test_github_https_url_is_supported(self) -> None:
        """An explicit GitHub HTTPS remote is normalised to ``owner/name``.

        Inventories sometimes record an explicit URL (for forks or
        mirrors); the same scope resolves regardless of which form is
        used.
        """
        # Arrange / Act
        scope = github_cache_scope("https://github.com/leanprover-community/physlib.git")

        # Assert
        assert "leanprover-community/physlib" == scope

    def test_local_paths_and_non_github_urls_are_skipped(self) -> None:
        """Local paths and non-GitHub URLs do not attempt remote cache fetches.

        ``warm_downstream_cache`` skips the warmup when this returns
        ``None`` — a downstream pointed at a filesystem checkout (or a
        non-GitHub host) has no shared cache to read from.
        """
        # Arrange — local path
        with tempfile.TemporaryDirectory() as tmp:
            local_repo = Path(tmp) / "local-downstream"
            local_repo.mkdir()

            # Act / Assert
            assert github_cache_scope(str(local_repo)) is None

        # Act / Assert — non-GitHub URL
        assert github_cache_scope("https://example.com/leanprover-community/physlib.git") is None


class TestCacheEnv:
    """Subprocess environment construction for hopscotch / lake."""

    def test_cache_env_sets_only_mathlib_cache_dir(self) -> None:
        """``cache_env`` sets ``MATHLIB_CACHE_DIR`` and nothing Lake-cache-related.

        The native cache uses Lake's default directory and settings.
        """
        # Arrange
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp) / "cache"

            # Act
            env = cache_env(cache_dir)

            # Assert
            assert "LAKE_ARTIFACT_CACHE" not in env, "Lake artifact cache must not be enabled by cache_env"
            assert "LAKE_CACHE_DIR" not in env
            assert str(cache_dir / "mathlib") == env["MATHLIB_CACHE_DIR"]

    def test_cache_env_strips_privilege_bearing_secrets(self) -> None:
        """Privilege-bearing CI secrets in ``os.environ`` do not appear in the returned env.

        The denylist (``POSTGRES_DSN``, ``ZULIP_API_KEY``,
        ``ZULIP_EMAIL``) is the in-process safety net for the secret-
        stripping invariant: even if a job boundary mis-configures
        ``env:`` blocks, hopscotch's child processes still cannot see
        these secrets.
        """
        # Arrange
        secret_env = {
            "POSTGRES_DSN": "postgresql://user:pass@host/db",
            "ZULIP_API_KEY": "zulip_fake",
            "ZULIP_EMAIL": "bot@example.com",
        }
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, secret_env):
                # Act
                env = cache_env(Path(tmp) / "cache")

            # Assert
            for key in secret_env:
                assert key not in env, f"{key} must not reach validation subprocesses"

    def test_cache_env_passes_github_token_through(self) -> None:
        """``GITHUB_TOKEN`` is preserved so hopscotch can authenticate API calls.

        Hopscotch reads ``GITHUB_TOKEN`` for rate-limited commit-range queries
        and strips it from the env of every ``lake`` / ``git`` child it spawns,
        so passing it through here is safe.  See ``Hopscotch.secretScrubEnv``
        in the hopscotch repo for the child-side enforcement.
        """
        # Arrange
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"GITHUB_TOKEN": "ghs_fake"}):
                # Act
                env = cache_env(Path(tmp) / "cache")

            # Assert
            assert env.get("GITHUB_TOKEN") == "ghs_fake", (
                "GITHUB_TOKEN must reach hopscotch so it can authenticate "
                "GitHub API calls; child-process isolation happens in hopscotch."
            )


class TestWarmDownstreamCache:
    """Best-effort ``lake cache get`` invocation before validation."""

    def test_warm_cache_uses_downstream_toolchain_and_repo_scope(self) -> None:
        """Warmup invokes ``lake cache get`` via ``elan`` with the downstream toolchain.

        The exact command line is the contract: the toolchain is read
        from the downstream's ``lean-toolchain`` file and the repo
        scope is the GitHub ``owner/name`` resolved by
        ``github_cache_scope``.  Either field changing silently would
        break cache lookups.
        """
        # Arrange
        with tempfile.TemporaryDirectory() as tmp:
            project_dir = Path(tmp) / "downstream"
            project_dir.mkdir()
            (project_dir / "lean-toolchain").write_text("leanprover/lean4:v4.20.0\n")
            output_dir = Path(tmp) / "artifacts"
            output_dir.mkdir()
            config = DownstreamConfig(
                name="physlib",
                repo="leanprover-community/physlib",
                default_branch="master",
            )
            env = cache_env(Path(tmp) / "cache")

            with patch("scripts.cache.run") as mock_run:
                mock_run.return_value = subprocess.CompletedProcess(
                    ["elan"], 0, stdout="cache fetched\n", stderr=""
                )

                # Act
                warm_downstream_cache(
                    config, project_dir=project_dir, output_dir=output_dir, env=env
                )

            # Assert
            mock_run.assert_called_once_with(
                [
                    "elan",
                    "run",
                    "leanprover/lean4:v4.20.0",
                    "lake",
                    "cache",
                    "get",
                    "--repo=leanprover-community/physlib",
                ],
                cwd=project_dir,
                check=False,
                env=env,
            )
            log_text = (output_dir / "downstream-cache-get.log").read_text()
            assert "exit_code: 0" in log_text, "The exit code is recorded so post-mortems can spot a failed warmup"

    def test_warm_cache_skips_non_github_repos(self) -> None:
        """Local-path downstreams record a skip note instead of fetching.

        A downstream pointed at a filesystem checkout has no shared
        Azure cache row to read.  Skipping (and logging the reason)
        rather than crashing keeps local-development setups working.
        """
        # Arrange
        with tempfile.TemporaryDirectory() as tmp:
            project_dir = Path(tmp) / "downstream"
            project_dir.mkdir()
            (project_dir / "lean-toolchain").write_text("leanprover/lean4:v4.20.0\n")
            output_dir = Path(tmp) / "artifacts"
            output_dir.mkdir()
            local_repo = Path(tmp) / "remote.git"
            local_repo.mkdir()
            config = DownstreamConfig(
                name="sandbox-downstream",
                repo=str(local_repo),
                default_branch="master",
            )

            with patch("scripts.cache.run") as mock_run:
                # Act
                warm_downstream_cache(
                    config,
                    project_dir=project_dir,
                    output_dir=output_dir,
                    env=cache_env(Path(tmp) / "cache"),
                )

            # Assert
            mock_run.assert_not_called()
            assert "Skipped `lake cache get`" in (output_dir / "downstream-cache-get.log").read_text(), "Skip reason must be recorded so the workflow log explains the no-op"
