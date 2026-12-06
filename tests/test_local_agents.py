import codecs
import json
from pathlib import Path
import tempfile
import unittest

from hub import local_agents as agents


class LocalAgentIntegrationTests(unittest.TestCase):
    def test_claw_skill_is_visible_only_in_intended_local_filters(self):
        raw = b'{"agents":{"list":[{"id":"a","skills":[]},{"id":"b","skills":["edit"]},{"id":"default"},{"id":"c","runtimeTarget":"remote","skills":[]}]}}'
        new, profiles = agents._claw_filters(raw)
        self.assertEqual(profiles, ["a", "b"])
        entries = json.loads(new)["agents"]["list"]
        self.assertEqual(entries[0]["skills"], [agents.NAME])
        self.assertEqual(entries[1]["skills"], [agents.NAME, "edit"])
        self.assertNotIn("skills", entries[2])
        self.assertEqual(entries[3]["skills"], [])
        self.assertEqual(agents._claw_filters(new)[0], new)

    def test_docker_profile_keeps_other_agents_and_preserves_conflicting_registry(self):
        cmd = ["python", "hub.py", "--data", "registry", "mcp", "--catalog-only"]
        raw = b'{"agents":{"other":{"toolsets":[]},"root":{"toolsets":[{"type":"mcp","command":"old"}]}}}'
        configured = agents._docker_config(raw, cmd)
        parsed = json.loads(configured)["agents"]
        self.assertEqual(parsed["other"], {"toolsets": []})
        self.assertEqual(parsed["root"]["toolsets"][1], {"type": "mcp", "command": "old"})
        self.assertEqual(agents._docker_config(configured, cmd), configured)
        with self.assertRaises(ValueError):
            agents._docker_config(configured, ["python", "other.py", *cmd[-2:]])

    def test_merge_only_the_selected_object_and_preserve_existing_bytes(self):
        cmd = [r"C:\Apps & Tools\python.exe", "整理", "mcp", "--catalog-only"]
        raw = codecs.BOM_UTF8 + b'{\r\n  "other": {"servers": {}},\r\n  "mcp": {"servers": {"old":42}}\r\n}\r\n'
        new = agents._json_config(raw, "mcp.servers", "basic", cmd)
        elsewhere, expected = new.split(b'"old":42')
        self.assertIn(b'"other": {"servers": {}}', elsewhere)
        self.assertEqual(expected, raw.split(b'"old":42')[1])
        self.assertTrue(new.startswith(codecs.BOM_UTF8))
        doc = json.loads(new)
        self.assertEqual(doc["mcp"]["servers"][agents.NAME], {"command": cmd[0], "args": cmd[1:]})
        self.assertEqual(new, agents._json_config(new, "mcp.servers", "basic", cmd))
        with self.assertRaises(ValueError):
            agents._json_config(new, "mcp.servers", "basic", ["other"])
        with self.assertRaises(ValueError):
            agents._json_config(b'{"mcpServers":{},"mcpServers":{}}', "mcpServers", "basic", cmd)

    def test_inventory_only_targets_detected_profiles_and_preserves_conflicts(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            args = dict(home=home, local=home / "local", roaming=home / "roaming", hermes=home / "hermes")
            for path, raw in [(".cline/data/settings/cline_mcp_settings.json", '{"mcpServers":{"x":{"transport":{}}}}'),
                              (".pi/agent/settings.json", "{}"), (".stepcode/config.toml", '# comment\n[mcp_servers.old]\ncommand="other"\n'),
                              (".cursor/mcp.json", "{broken"), ("roaming/CherryStudio/settings.json", "{}")]:
                dest = home / path
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(raw, encoding="utf-8")
            def run(install):
                return {r["agent"]: r for r in agents.connect(install=install, **args)}
            plan = run(False)
            self.assertEqual(plan["Pi"]["status"], "available")
            self.assertFalse(Path(plan["Pi"]["path"]).exists())
            done = run(True)
            self.assertEqual(set(done), {"StepCode", "Pi", "Cline", "Cursor"})
            self.assertEqual(done["Cursor"]["status"], "skipped")
            self.assertEqual(Path(done["Cursor"]["path"]).read_bytes(), b"{broken")
            self.assertEqual((home / "roaming/CherryStudio/settings.json").read_bytes(), b"{}")
            servers = json.loads(Path(done["Cline"]["path"]).read_bytes())["mcpServers"]
            self.assertEqual(servers[agents.NAME]["transport"]["args"][-2:], ["mcp", "--catalog-only"])
            self.assertTrue(Path(done["StepCode"]["path"]).read_bytes().startswith(b'# comment'))
            self.assertEqual(run(True)["Cline"]["status"], "configured")
            skill = Path(done["Pi"]["path"])
            skill.write_text("my skill", encoding="utf-8")
            self.assertEqual(run(True)["Pi"]["status"], "skipped")
            self.assertEqual(skill.read_bytes(), b"my skill")
