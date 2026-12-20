import json
import re
import tempfile
import unittest
import zipfile
from pathlib import Path

from coach_service.engine import OPS
from coach_service.mcp import schemas
from scripts.package_coach import BASE, INCLUDE, mcp, package


class Plugin(unittest.TestCase):
    def test_minimal_zip_and_optional_approved_endpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            for i, options in enumerate(({}, {"origin": "https://chronicle.test"})):
                dest = Path(tmp) / f"{i}.zip"
                package(dest, **options)
                with zipfile.ZipFile(dest) as z:
                    self.assertEqual(
                        set(z.namelist()), set(INCLUDE) | ({"mcp.json"} if options else set())
                    )
                    self.assertEqual(json.loads(z.read("plugin.json"))["name"], "chronicle-api")
                    self.assertIsNone(z.testzip())
                    if options:
                        server = json.loads(z.read("mcp.json"))["mcpServers"]["chronicle"]
                        self.assertEqual(
                            server, {"type": "streamable-http", "url": "https://chronicle.test/mcp"}
                        )
                with self.assertRaises(FileExistsError):
                    package(dest)
        for bad in (
            "http://chronicle.test",
            "https://user:key@chronicle.test",
            "https://chronicle.test/private",
            "https://chronicle.test?token=placeholder",
            "https://chronicle.test/#secret",
            "https://localhost",
        ):
            with self.assertRaises(ValueError):
                mcp(bad)

    def test_query_examples_cover_the_real_vocabulary(self):
        ref = (BASE / INCLUDE[-1]).read_text(encoding="utf8")
        examples = [json.loads(s) for s in re.findall(r'\x60(\{"op":.*?\})\x60', ref)]
        advertised = schemas()["query"]["properties"]
        self.assertEqual(set(OPS), set(advertised["op"]["enum"]))
        self.assertEqual({q["op"] for q in examples}, set(OPS) - {"capabilities"})
        for q in examples:
            self.assertFalse(set(q) - OPS[q["op"]] - {"op"})
            self.assertFalse(set(q) - set(advertised))
