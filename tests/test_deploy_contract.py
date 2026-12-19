import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class DeployContractTests(unittest.TestCase):
    def test_checkout_test_command_and_memory_skill_match_contract_v2(self):
        contributing = (ROOT / "CONTRIBUTING.md").read_text()
        skill = (ROOT / "docs" / "skills" / "memory-writing.md").read_text()

        self.assertIn(
            "PYTHONPATH=$PWD:/path/to/hermes-agent /path/to/hermes-agent/venv/bin/python -m pytest -q tests",
            contributing,
        )
        self.assertIn("facts=[", skill)
        self.assertIn("tier=2", skill)
        self.assertNotIn("lancedb_add(content=", skill)
        self.assertNotIn('tier="2"', skill)

    def test_compose_passes_every_maintenance_threshold_to_the_container(self):
        # The thresholds are read by maintenance.py inside the container; a variable
        # the compose file does not pass through is documented but has no effect.
        import re
        compose = (ROOT / "docker-compose.yml").read_text()
        example = (ROOT / ".env.example").read_text()
        source = (ROOT / "server" / "maintenance.py").read_text()
        names = set(re.findall(r'"(LANCEDB_(?:MAINTENANCE|ROUTINE)_[A-Z_]+)"', source))
        self.assertGreaterEqual(len(names), 5)
        for name in sorted(names | {"LANCEDB_VIZ_TRUSTED_HOSTS"}):
            self.assertIn(f"- {name}=${{{name}:-}}", compose, name)
            self.assertRegex(example, rf"(?m)^{name}=", name)

    def test_empty_threshold_falls_back_to_the_default(self):
        import os
        from unittest.mock import patch
        from server.maintenance import _positive_int_env
        with patch.dict(os.environ, {"LANCEDB_X": ""}):
            self.assertEqual(16, _positive_int_env("LANCEDB_X", 16))
        with patch.dict(os.environ, {"LANCEDB_X": "40"}):
            self.assertEqual(40, _positive_int_env("LANCEDB_X", 16))

    def test_local_deploy_targets_primary_docker_viz(self):
        script = (ROOT / "scripts" / "deploy-local.sh").read_text()
        unit = (ROOT / "systemd" / "lancedb-viz.service").read_text()

        self.assertIn('CANONICAL="$HERMES_HOME/plugins/lancedb-suite"', script)
        self.assertIn('RUNTIME="$HERMES_AGENT_HOME/plugins/memory/lancedb-suite"', script)
        self.assertIn('VIZ="$HERMES_HOME/lancedb-viz"', script)
        # Every module is deployed, not a fixed list: a list once left hubs.py behind
        # and the provider could no longer import after a gateway restart.
        self.assertIn('for file in plugin.yaml $(cd "$ROOT/plugin" && ls *.py); do', script)
        self.assertIn('"$ROOT"/plugin/skills/*/', script)
        self.assertIn("lancedb-viz.service", script)
        self.assertIn("lancedb-viz-maintenance.timer", script)
        self.assertIn("enable --now lancedb-viz-maintenance.timer", script)
        self.assertIn("compact-if-needed.py", script)
        self.assertIn("--port 7778", unit)
        self.assertIn("docker restart", script)
        self.assertIn("127.0.0.1:7777", script)
        self.assertIn("wait_for_http", script)
        self.assertIn("--dry-run", script)

        maintenance_service = (
            ROOT / "systemd" / "lancedb-viz-maintenance.service"
        ).read_text()
        maintenance_timer = (
            ROOT / "systemd" / "lancedb-viz-maintenance.timer"
        ).read_text()
        self.assertIn("http://127.0.0.1:7777", maintenance_service)
        self.assertIn("TimeoutStartSec=30min", maintenance_service)
        self.assertIn("OnUnitActiveSec=1h", maintenance_timer)
        self.assertIn("Persistent=true", maintenance_timer)

    def test_verify_defaults_to_docker_7777_with_optional_systemd_mode(self):
        script = (ROOT / "scripts" / "verify-setup.sh").read_text()

        self.assertIn("http://127.0.0.1:7777", script)
        self.assertIn("LANCEDB_VIZ_MODE", script)
        self.assertIn('if [[ "$VIZ_MODE" == "systemd" ]]', script)
        self.assertIn("$BASE_URL/api/typed-edges", script)
        self.assertNotIn("$BASE_URL/api/graph?cluster=raw", script)

    def test_setup_and_memory_system_skill_match_the_canonical_deployment(self):
        setup = (ROOT / "docs" / "setup.md").read_text()
        skill = (ROOT / "docs" / "skills" / "lancedb-memory-system.md").read_text()

        for document in (setup, skill):
            self.assertIn("lancedb==0.34.0", document)
            self.assertIn("docker compose up -d --build", document)
            self.assertNotIn("hermes-hub", document)   # public docs: no private deployment
            self.assertRegex(document, r"hermes gateway restart|hermes-gateway")
            self.assertIn("benchmark-retrieval.py", document)
            self.assertIn("/api/maintenance/compact", document)

        self.assertIn("SEARCH_MIN_BM25_SCORE", skill)
        self.assertIn("SEARCH_MAX_COSINE_DISTANCE", skill)
        self.assertNotIn("## Viz (localhost:7778)", skill)
        self.assertNotIn("API LanceDB 0.33.0", skill)
        self.assertNotIn("uv pip install lancedb pyarrow", skill)


if __name__ == "__main__":
    unittest.main()
