"""Exercise the exact stdio command shipped in a generated project organizer plugin."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from hub import agent_plugin, core


class AgentPluginTests(unittest.TestCase):
    def test_catalog_discovery_and_atomic_organization_from_another_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            data = root / "登记 data"
            with patch.object(core, "DATA_DIR", data), patch.object(core, "REGISTRY_FILE", data / "hub.json"):
                for parent in ("left", "right"):
                    project = root / parent / "demo"
                    project.mkdir(parents=True)
                    core.add_project(str(project), name="Demo")
                package = agent_plugin.prepare()
                market = Path(package["marketplacePath"])
                catalog = json.loads((market / ".agents/plugins/marketplace.json").read_text("utf-8"))
                plugin = market / catalog["plugins"][0]["source"]["path"]
                manifest = json.loads((plugin / ".codex-plugin/plugin.json").read_text("utf-8"))
                skill, = (plugin / manifest["skills"]).glob("*/SKILL.md")
                self.assertTrue(skill.is_file())
                config = json.loads((plugin / manifest["mcpServers"]).read_text("utf-8"))
                launch = config["mcpServers"]["project-hub-catalog"]
                with subprocess.Popen([launch["command"], *launch["args"]], cwd=root, stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, encoding="utf-8") as proc:
                    def request(method, params=None):
                        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                                                     "params": params or {}}) + "\n")
                        proc.stdin.flush()
                        return json.loads(proc.stdout.readline())
                    def call(tool, **arguments):
                        return request("tools/call", {"name": tool, "arguments": arguments})["result"]
                    try:
                        self.assertIn("hub_catalog", request("initialize")["result"]["instructions"])
                        tools = request("tools/list")["result"]["tools"]
                        self.assertEqual({t["name"] for t in tools}, {"hub_catalog", "hub_search", "hub_info", "hub_organize"})
                        self.assertEqual(request("tools/call", {"name": "hub_push"})["error"]["code"], -32602)
                        self.assertEqual(call("hub_catalog")["structuredContent"]["projectCount"], 2)
                        rows = call("hub_search", query="Demo")["structuredContent"]["items"]
                        selected = next(p for p in rows if Path(p["path"]).parent.name == "right")
                        ref = selected["ref"]
                        self.assertTrue(call("hub_organize", projects=["Demo"], group="Tools")["isError"])
                        self.assertTrue(call("hub_organize", projects=[ref, "id:missing"], group="Tools")["isError"])
                        self.assertTrue(call("hub_organize", projects=[ref], addTags="oops")["isError"])
                        self.assertEqual(len(call("hub_catalog")["structuredContent"]["groups"]), 1)
                        for _ in range(2):
                            changed = call("hub_organize", projects=[ref], group="Tools", addTags=["CLI"])
                            self.assertEqual(changed["structuredContent"]["projects"], [ref])
                        result, = call("hub_search", group="Tools", tags=["cli"])["structuredContent"]["items"]
                        self.assertEqual((result["ref"], result["tags"]), (ref, ["CLI"]))
                        self.assertTrue(Path(result["path"]).is_dir())
                    finally:
                        proc.stdin.close()
                        proc.wait(timeout=10)
                self.assertEqual(proc.returncode, 0)
