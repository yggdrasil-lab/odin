"""Container smoke test for the odin qmd service image.

Builds the local qmd image, verifies BM25 indexing honors ignore globs on a
synthetic vault fixture, and asserts stdio MCP initialize JSON-RPC output.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[2]
QMD_CONTEXT = REPO_ROOT / "qmd"
IMAGE_TAG = "odin-qmd:test"
TEST_TIMEOUT_SECONDS = 180


def _run_cmd(
    args: list[str],
    *,
    stdin_text: str | None = None,
    timeout: int = TEST_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        input=stdin_text,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _create_fixture_dirs(base_dir: Path) -> tuple[Path, Path, Path]:
    vault_dir = base_dir / "vault"
    cache_dir = base_dir / "cache"
    config_dir = base_dir / "config"
    for directory in (vault_dir, cache_dir, config_dir):
        directory.mkdir(parents=True, exist_ok=True)
    os.chmod(cache_dir, 0o777)
    os.chmod(config_dir, 0o777)

    files = {
        "01-areas/90-infrastructure.md": (
            "# Infrastructure\n\nPrimary homelab overview note.\n"
        ),
        "04-references/systems/Mnemosyne Export - Test.md": (
            "# Mnemosyne Export - Test\n\n"
            "Synthetic sentinel phrase: zephyr-obsidian-alpha.\n"
        ),
        "x/archived-secret.md": (
            "# Archived Secret\n\n"
            "Ignored sentinel phrase: zephyr-obsidian-alpha.\n"
        ),
        "assets/screenshots/Iris/ignored.md": (
            "# Ignored Screenshot Note\n\n"
            "Ignored sentinel phrase: zephyr-obsidian-alpha.\n"
        ),
    }
    for rel_path, content in files.items():
        target = vault_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    return vault_dir, cache_dir, config_dir


def _docker_run_args(
    vault_dir: Path,
    cache_dir: Path,
    config_dir: Path,
    command: list[str],
    *,
    interactive: bool = False,
) -> list[str]:
    args = ["docker", "run", "--rm"]
    if interactive:
        args.append("-i")
    args.extend(
        [
            "--user",
            "1000:1000",
            "-e",
            "QMD_LLAMA_GPU=false",
            "-e",
            "XDG_CACHE_HOME=/opt/qmd/cache",
            "-e",
            "XDG_CONFIG_HOME=/opt/qmd/config",
            "-e",
            "HOME=/opt/qmd",
            "-v",
            f"{vault_dir}:/vault:ro",
            "-v",
            f"{cache_dir}:/opt/qmd/cache:rw",
            "-v",
            f"{config_dir}:/opt/qmd/config:rw",
            IMAGE_TAG,
            *command,
        ]
    )
    return args


def _parse_jsonrpc_response(stdout: str, expected_id: int) -> dict[str, object]:
    for line in stdout.splitlines():
        candidate = line.strip()
        if not candidate.startswith("{"):
            continue
        payload = json.loads(candidate)
        if payload.get("id") == expected_id:
            return payload
    raise AssertionError(f"No JSON-RPC response with id={expected_id} in stdout:\n{stdout}")


class TestQmdContainer(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        build = _run_cmd(
            ["docker", "build", "-t", IMAGE_TAG, str(QMD_CONTEXT)],
            timeout=600,
        )
        if build.returncode != 0:
            raise RuntimeError(
                f"docker build failed (rc={build.returncode}):\n"
                f"STDOUT:\n{build.stdout}\nSTDERR:\n{build.stderr}"
            )

    def test_bm25_index_excludes_ignored_paths_and_mcp_initializes(self) -> None:
        temp_root = Path(tempfile.mkdtemp(prefix="odin-qmd-test-"))
        try:
            vault_dir, cache_dir, config_dir = _create_fixture_dirs(temp_root)
            self._assert_cli_succeeds(vault_dir, cache_dir, config_dir, ["qmd", "update"])
            status = self._assert_cli_succeeds(
                vault_dir, cache_dir, config_dir, ["qmd", "status"]
            )
            self.assertIn("vault", status.stdout.lower())

            search = self._assert_cli_succeeds(
                vault_dir,
                cache_dir,
                config_dir,
                ["qmd", "search", "zephyr-obsidian-alpha"],
            )
            combined_output = f"{search.stdout}\n{search.stderr}"
            self.assertIn("Mnemosyne Export - Test", combined_output)
            self.assertNotIn("x/archived-secret.md", combined_output)
            self.assertNotIn("archived-secret", combined_output)
            self.assertNotIn("assets/screenshots", combined_output)
            self.assertNotIn("ignored.md", combined_output)

            self._assert_mcp_initialize(vault_dir, cache_dir, config_dir)
        finally:
            shutil.rmtree(temp_root, ignore_errors=True)

    def _assert_cli_succeeds(
        self,
        vault_dir: Path,
        cache_dir: Path,
        config_dir: Path,
        command: list[str],
    ) -> subprocess.CompletedProcess[str]:
        result = _run_cmd(_docker_run_args(vault_dir, cache_dir, config_dir, command))
        self.assertEqual(
            result.returncode,
            0,
            f"Command {command} failed (rc={result.returncode}):\n"
            f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}",
        )
        return result

    def _assert_mcp_initialize(
        self,
        vault_dir: Path,
        cache_dir: Path,
        config_dir: Path,
    ) -> None:
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "odin-qmd-smoke", "version": "1.0.0"},
            },
        }
        result = _run_cmd(
            _docker_run_args(
                vault_dir,
                cache_dir,
                config_dir,
                ["qmd", "mcp"],
                interactive=True,
            ),
            stdin_text=json.dumps(request) + "\n",
        )
        self.assertEqual(
            result.returncode,
            0,
            f"qmd mcp failed (rc={result.returncode}):\n"
            f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}",
        )
        payload = _parse_jsonrpc_response(result.stdout, expected_id=1)
        self.assertIn("result", payload, f"Expected JSON-RPC result, got: {payload}")


if __name__ == "__main__":
    unittest.main()
