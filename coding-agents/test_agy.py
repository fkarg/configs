"""Contract tests for scripts/agy, the agy relay wrapper."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path


WRAPPER = Path(__file__).resolve().parent.parent / "scripts" / "agy"


def write_executable(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)


class AgyWrapperTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.bin = self.home / "bin"
        self.bin.mkdir()
        # The fake agy records its argv and the env vars the wrapper controls.
        write_executable(
            self.bin / "agy",
            'printf "%s\\n" "$@" > "$HOME/args"\n'
            'env > "$HOME/env"\n',
        )
        self.nc_status = self.bin / "nc-status"
        write_executable(self.bin / "nc", f'exit "$(cat {self.nc_status} 2>/dev/null || echo 0)"\n')
        self.token_file = self.home / ".config" / "cliproxyapi" / "agy-relay-token"

    def run_wrapper(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = {
            "HOME": str(self.home),
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "GEMINI_API_KEY": "should-be-dropped",
        }
        return subprocess.run(
            [str(WRAPPER), *args], env=env, capture_output=True, text=True
        )

    def recorded_env(self) -> dict[str, str]:
        lines = (self.home / "env").read_text().splitlines()
        return dict(line.split("=", 1) for line in lines if "=" in line)

    def write_token(self, token: str = "relay-token-123") -> None:
        self.token_file.parent.mkdir(parents=True)
        self.token_file.write_text(token + "\n")

    def test_without_token_runs_agy_unchanged(self) -> None:
        result = self.run_wrapper("--version")
        self.assertEqual(result.returncode, 0, result.stderr)
        env = self.recorded_env()
        self.assertNotIn("CLOUD_CODE_URL", env)
        self.assertNotIn("HTTPS_PROXY", env)
        self.assertEqual(env["GEMINI_API_KEY"], "should-be-dropped")

    def test_with_token_routes_through_relay_and_block_proxy(self) -> None:
        self.write_token()
        result = self.run_wrapper("-p", "hi")
        self.assertEqual(result.returncode, 0, result.stderr)
        env = self.recorded_env()

        relay = env["CLOUD_CODE_URL"]
        self.assertRegex(relay, r"^http://127\.0\.0\.1:8317/agy/[0-9a-f-]{36}$")
        self.assertEqual(env["AICODE_ENDPOINT_URL"], relay)
        self.assertEqual(env["BAICODE_ENDPOINT_URL"], relay)
        self.assertEqual(env["USER_INFO_OVERRIDE_URL"], relay + "/oauth2/v2/userinfo")
        self.assertEqual(env["HTTPS_PROXY"], "http://127.0.0.1:8318")
        self.assertEqual(env["https_proxy"], "http://127.0.0.1:8318")
        self.assertIn("127.0.0.1", env["NO_PROXY"].split(","))
        self.assertNotIn("GEMINI_API_KEY", env)
        self.assertEqual((self.home / "args").read_text().split(), ["-p", "hi"])

        login = self.home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
        self.assertEqual(stat.S_IMODE(login.stat().st_mode), 0o600)
        self.assertEqual(json.loads(login.read_text())["token"]["access_token"], "relay-token-123")

    def test_each_process_gets_its_own_relay_session(self) -> None:
        self.write_token()
        self.run_wrapper()
        first = self.recorded_env()["CLOUD_CODE_URL"]
        self.run_wrapper()
        self.assertNotEqual(self.recorded_env()["CLOUD_CODE_URL"], first)

    def test_acp_disables_telemetry(self) -> None:
        self.write_token()
        self.run_wrapper("acp", "--stdio")
        self.assertEqual(
            (self.home / "args").read_text().split(),
            ["acp", "--disable-telemetry", "--stdio"],
        )

    def test_refuses_to_start_without_block_proxy_or_tunnel(self) -> None:
        self.write_token()
        self.nc_status.write_text("1")
        result = self.run_wrapper()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("agy-blockproxy is not listening", result.stderr)
        self.assertFalse((self.home / "env").exists())

    def test_rejects_token_that_would_break_the_login_json(self) -> None:
        self.write_token('bad"token')
        result = self.run_wrapper()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.home / "env").exists())


if __name__ == "__main__":
    unittest.main()
