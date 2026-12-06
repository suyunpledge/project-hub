import http.client
import json
import os
import sys
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hub import core, swe_agent, swe_install


class SweCatalogTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "local Docker named pipes")
    def test_only_local_docker_endpoint_can_receive_the_catalog(self):
        deployment = SimpleNamespace(type="docker", container_runtime="docker")
        with patch.dict(os.environ, {"DOCKER_CONTEXT": "", "DOCKER_HOST": "npipe:////./pipe/docker_engine"}):
            self.assertTrue(swe_agent._local_docker(deployment))
            for endpoint in ["ssh://builder", "tcp://server:2376", "npipe:////server/pipe/docker_engine"]:
                os.environ["DOCKER_HOST"] = endpoint
                self.assertFalse(swe_agent._local_docker(deployment))
            os.environ.update(DOCKER_HOST="npipe:////./pipe/docker_engine", DOCKER_CONTEXT="remote-builder")
            with patch.object(swe_agent.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout="ssh://builder")):
                self.assertFalse(swe_agent._local_docker(deployment))

    @unittest.skipUnless(find_spec("sweagent") is not None, "requires native SWE-agent")
    def test_native_model_sees_the_tools_and_session_secret_stays_out_of_config(self):
        from sweagent.tools.tools import ToolConfig

        config = SimpleNamespace(env_var_path=None, agent=SimpleNamespace(tools=ToolConfig(), templates=SimpleNamespace(system_template="Test")),
                                 env=SimpleNamespace(deployment=None))
        injected = {}
        hooks = []
        env = SimpleNamespace(write_file=injected.__setitem__, add_hook=hooks.append)
        runner = SimpleNamespace(env=env, run=lambda: hooks[0].on_environment_startup())
        factory = SimpleNamespace(from_config=lambda c: runner)
        with patch.object(swe_agent, "_local_docker", return_value=True):
            swe_agent.run(config, factory, sys.executable, Path.cwd())
        tool_config = config.agent.tools
        names = {t["function"]["name"] for t in tool_config.tools}
        self.assertTrue({"project_hub_find", "project_hub_groups", "project_hub_organize"} <= names)
        self.assertIn("project_hub_find", config.agent.templates.system_template)
        connection = json.loads(injected[swe_agent.SESSION_FILE])
        self.assertNotIn(connection["token"], tool_config.model_dump_json())
        with self.assertRaises(OSError):
            http.client.HTTPConnection("127.0.0.1", connection["port"], timeout=2).connect()

    def test_authenticated_session_persists_only_exact_ref_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            with patch.object(core, "DATA_DIR", data), patch.object(core, "REGISTRY_FILE", data / "hub.json"):
                for side in ["left", "right"]:
                    path = Path(tmp) / side / "demo"
                    path.mkdir(parents=True)
                    core.add_project(str(path), name="Demo")
                with swe_agent.session(sys.executable, data) as session:
                    def call(op, args, token=None):
                        conn = http.client.HTTPConnection("127.0.0.1", session["port"], timeout=10)
                        try:
                            conn.request("POST", "/catalog", json.dumps({"operation": op, "args": args}),
                                         {"Authorization": "Bearer " + (token or session["token"])})
                            response = conn.getresponse()
                            raw = response.read()
                            return response.status, json.loads(raw) if response.status != 403 else None
                        finally:
                            conn.close()
                    self.assertEqual(call("groups", [], "wrong")[0], 403)
                    self.assertEqual(call("hub_push", [])[0], 400)
                    status, result = call("find", ["Demo"])
                    self.assertEqual((status, result["total"]), (200, 2))
                    ref = next(r["ref"] for r in result["items"] if Path(r["path"]).parent.name == "right")
                    self.assertEqual(call("organize", ["Demo", "group", "工具"])[0], 400)
                    for _ in range(2):
                        self.assertEqual(call("organize", [ref, "tag", "可运行"])[0], 200)
                        self.assertEqual(call("organize", [ref, "group", "工具"])[0], 200)
                    self.assertEqual(call("organize", ["id:missing", "tag", "不存在"])[0], 422)
                state = core.load_registry()
                selected = core.find_project(ref)
                self.assertEqual(selected["tags"], ["可运行"])
                self.assertEqual(selected["group"], core.find_group(state, "工具")["id"])
                other, = [p for p in state["projects"] if p["id"] != selected["id"]]
                self.assertEqual(other["group"], "default")
                self.assertFalse(other.get("tags"))

    @unittest.skipUnless(sys.platform == "win32", "Docker Desktop Windows registration")
    def test_registration_is_reversible_and_preserves_other_source_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sweagent/run/run_single.py"
            path.parent.mkdir(parents=True)
            original = (swe_install.FUNCTION + swe_install.ORIGINAL).replace("\n", "\r\n").encode()
            path.write_bytes(original)
            self.assertEqual(swe_install.setup(install=True, root=tmp)["status"], "installed")
            self.assertEqual(swe_install.setup(install=True, root=tmp)["status"], "configured")
            path.write_bytes(path.read_bytes() + b"\r\n# other changes\r\n")
            self.assertEqual(swe_install.setup(remove=True, root=tmp)["status"], "removed")
            self.assertEqual(path.read_bytes(), original + b"\r\n# other changes\r\n")
