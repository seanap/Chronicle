"""The pull-only reference stack must track the existing Compose contract."""

import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
DOCKGE = ROOT / "deploy" / "dockge"


class Config(unittest.TestCase):
    def test_only_build_and_image_change_for_pull_based_stack(self):
        source = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
        pulled = yaml.safe_load((DOCKGE / "compose.yaml").read_text())
        self.assertEqual(set(source["services"]), {"chronicle-worker", "chronicle-api"})
        for service in source["services"].values():
            service.pop("build")
            service["image"] = "seanap/chronicle:latest"
        self.assertEqual(source, pulled)

    def test_drive_is_optional_with_no_inbound_port_or_main_credentials(self):
        doc = yaml.safe_load((DOCKGE / "drive.optional.yaml").read_text())
        self.assertEqual(list(doc["services"]), ["chronicle-drive"])
        drive = doc["services"]["chronicle-drive"]
        self.assertEqual(drive["image"], "seanap/chronicle:latest")
        self.assertTrue(drive["read_only"])
        self.assertEqual(drive["cap_drop"], ["ALL"])
        self.assertFalse(set(drive) & {"build", "env_file", "ports", "expose", "privileged"})
        self.assertEqual(set(drive["environment"]), {"COACH_INDEX", "COACH_DRIVE_STATE", "COACH_TZ"})
        self.assertEqual(
            drive["volumes"], ["./data/coach:/coach-index:ro", "./coach-drive:/coach-drive"]
        )

    def test_proxy_allows_only_coach_web_routes(self):
        from chronicle.api_server import app

        text = (DOCKGE / "Caddyfile.example").read_text()
        paths = next(line.split()[2:] for line in text.splitlines() if "@coach path" in line)
        declared = {
            str(rule) for rule in app.url_map.iter_rules() if rule.endpoint.startswith("coach_web.")
        }
        self.assertEqual(set(paths), declared)
        self.assertTrue(all(p.startswith(("/oauth/", "/.well-known/")) or p == "/mcp" for p in paths))
        self.assertIn("respond 404", text)
