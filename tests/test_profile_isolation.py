"""Profile isolation and catalog trust boundary.

Two profiles can share one process (the gateway) and one host (the visualizer):
- embedding settings belong to each provider's store, never to os.environ;
- the compose mounts and the systemd units follow HERMES_HOME;
- deploy-local.sh never replaces a catalog-installed plugin unless told to.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from plugin import LanceDBMemoryProvider
import plugin.store as store_module

ROOT = Path(__file__).resolve().parents[1]


class FakeResponse:
    def raise_for_status(self):
        return None

    def json(self):
        return {"embeddings": [list(np.ones(768, dtype=np.float32))]}


class RecordingClient:
    def __init__(self):
        self.payloads = []

    def post(self, url, json=None, timeout=None):
        self.payloads.append(json)
        return FakeResponse()


class EmbedSettingsPerStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.saved_env = {
            key: os.environ.get(key) for key in ("LANCE_EMBED_MODEL", "LANCE_EMBED_KEEP_ALIVE")
        }
        for key in self.saved_env:
            os.environ.pop(key, None)
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for key, value in self.saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _provider(self, name, model, keep_alive):
        provider = LanceDBMemoryProvider(
            config={
                "db_path": str(Path(self.tmp.name) / name),
                "embed_model": model,
                "embed_keep_alive": keep_alive,
            }
        )
        provider.initialize(f"session-{name}")
        return provider

    def test_second_profile_does_not_overwrite_the_first_profiles_model(self):
        profile_a = self._provider("a", "model-a", "10m")
        profile_b = self._provider("b", "model-b", "-1")

        self.assertNotIn("LANCE_EMBED_MODEL", os.environ)
        self.assertNotIn("LANCE_EMBED_KEEP_ALIVE", os.environ)
        self.assertEqual("model-a", profile_a._store.embed_model)
        self.assertEqual("10m", profile_a._store.embed_keep_alive)
        self.assertEqual("model-b", profile_b._store.embed_model)
        self.assertEqual("-1", profile_b._store.embed_keep_alive)

    def test_each_store_sends_its_own_model_to_ollama(self):
        profile_a = self._provider("a", "model-a", "10m")
        profile_b = self._provider("b", "model-b", None)
        client = RecordingClient()
        with patch.object(store_module, "_embed_client", lambda: client):
            profile_a._store._embed("hello")
            profile_b._store._embed("hello")

        self.assertEqual(["model-a", "model-b"], [p["model"] for p in client.payloads])
        self.assertEqual("10m", client.payloads[0]["keep_alive"])
        self.assertEqual(
            store_module.DEFAULT_EMBED_KEEP_ALIVE, client.payloads[1]["keep_alive"]
        )

    def test_unset_store_settings_still_follow_the_environment(self):
        store = store_module.LanceDBStore(Path(self.tmp.name) / "env")
        os.environ["LANCE_EMBED_MODEL"] = "env-model"
        self.assertEqual("env-model", store.embed_model)


class ComposeFollowsHermesHomeTests(unittest.TestCase):
    def test_host_mounts_follow_hermes_home(self):
        compose = (ROOT / "docker-compose.yml").read_text()
        for target in ("lancedb", "backups", "plugins/lancedb-suite"):
            self.assertIn(
                f"- ${{HERMES_HOME:-~/.hermes}}/{target}:/home/hermes/.hermes/{target}:", compose
            )
        self.assertNotIn("- ~/.hermes/", compose)


@unittest.skipIf(sys.platform == "win32" or not shutil.which("bash"), "bash script")
class DeployLocalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.home = self.base / "home"
        self.hermes_home = self.home / ".hermes" / "profiles" / "work"
        self.plugin_dir = self.hermes_home / "plugins" / "lancedb-suite"
        self.plugin_dir.mkdir(parents=True)
        (self.plugin_dir / ".hermes-catalog.json").write_text(
            json.dumps({"catalog_name": "lancedb-suite", "sha": "0" * 40})
        )
        (self.plugin_dir / "store.py").write_text("# catalog-pinned\n")
        # Stubs: the script restarts docker/systemd and polls the viz over HTTP.
        bin_dir = self.base / "bin"
        bin_dir.mkdir()
        for name, body in {
            "docker": 'if [ "$1" = inspect ]; then echo true; fi',
            "systemctl": "exit 0",
            "curl": "exit 0",
        }.items():
            stub = bin_dir / name
            stub.write_text(f"#!/bin/sh\n{body}\n")
            stub.chmod(0o755)
        self.env = {
            **os.environ,
            "HOME": str(self.home),
            "HERMES_HOME": str(self.hermes_home),
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        }

    def _deploy(self, *args):
        return subprocess.run(
            ["bash", str(ROOT / "scripts" / "deploy-local.sh"), *args],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=120,
        )

    def test_refuses_to_overwrite_a_catalog_install_by_default(self):
        result = self._deploy()
        self.assertEqual(3, result.returncode, result.stderr)
        self.assertIn("--viz-only", result.stderr)
        self.assertEqual("# catalog-pinned\n", (self.plugin_dir / "store.py").read_text())
        self.assertFalse((self.hermes_home / "lancedb-viz").exists())

    def test_viz_only_leaves_the_plugin_and_renders_units_on_hermes_home(self):
        result = self._deploy("--viz-only")
        self.assertEqual(0, result.returncode, result.stderr)

        self.assertEqual("# catalog-pinned\n", (self.plugin_dir / "store.py").read_text())
        self.assertEqual(["store.py"], sorted(p.name for p in self.plugin_dir.glob("*.py")))
        self.assertFalse((self.hermes_home / "hermes-agent").exists())
        self.assertTrue((self.hermes_home / "lancedb-viz" / "server.py").is_file())

        units = self.home / ".config" / "systemd" / "user"
        viz_unit = (units / "lancedb-viz.service").read_text()
        maintenance_unit = (units / "lancedb-viz-maintenance.service").read_text()
        self.assertIn(f"Environment=HERMES_HOME={self.hermes_home}\n", viz_unit)
        self.assertIn(f"WorkingDirectory={self.hermes_home}/lancedb-viz\n", viz_unit)
        self.assertIn(f"{self.hermes_home}/lancedb-viz/scripts/compact-if-needed.py", maintenance_unit)
        self.assertNotIn("%h/.hermes", viz_unit + maintenance_unit)

    def test_explicit_opt_in_deploys_the_plugin_over_a_catalog_install(self):
        result = self._deploy("--overwrite-catalog-plugin")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(
            (ROOT / "plugin" / "store.py").read_text(), (self.plugin_dir / "store.py").read_text()
        )


class SetupSkillTrustBoundaryTests(unittest.TestCase):
    def test_setup_checks_out_the_catalog_sha_and_deploys_the_viz_only(self):
        skill = (ROOT / "plugin" / "skills" / "lancedb-setup" / "SKILL.md").read_text()
        setup = (ROOT / "docs" / "setup.md").read_text()
        for document in (skill, setup):
            self.assertIn(".hermes-catalog.json", document)
            self.assertIn('["sha"]', document)
            self.assertIn("deploy-local.sh --viz-only", document)
        self.assertNotIn("./scripts/deploy-local.sh` (", skill)
        self.assertIn("--viz-only --systemd-fallback", skill)


if __name__ == "__main__":
    unittest.main()
