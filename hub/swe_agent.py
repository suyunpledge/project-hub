"""A per-run catalog connection for SWE-agent 1.x on Docker Desktop."""
import hmac
import json
import os
import secrets
import subprocess
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUNDLE = Path(__file__).resolve().parent / "plugin_assets" / "swe_project_hub"
SESSION_FILE = "/root/.project-hub-session.json"
CATALOG_GUIDE = (
    "Project Hub is connected to the Windows host in this session. For project catalog tasks, "
    "call project_hub_find <query> to look up the registered project. Use its exact id: reference "
    "with project_hub_organize <ref> <action> <value>. If names match several projects, use the "
    "requested path or ask which id to update. The actions are tag, untag and group. "
    "Use project_hub_groups to list groups and project_hub_find <ref> to check the saved result. "
    "When the user asks you to make a change, execute the tools and read their results."
)


def _catalog_request(python, data, operation, args):
    if not isinstance(args, list) or not all(isinstance(v, str) and len(v) <= 1024 for v in args):
        raise ValueError("Expected a list of text arguments.")
    if operation == "find" and len(args) == 1:
        tool, params = "hub_search", {"query": args[0]}
    elif operation == "groups" and not args:
        tool, params = "hub_catalog", {}
    elif operation == "organize" and len(args) == 3:
        ref, action, value = args
        if not ref.startswith("id:") or not ref[3:].strip() or not value.strip():
            raise ValueError("Use the exact id: reference returned by project_hub_find and a non-empty value.")
        field = {"tag": "addTags", "untag": "removeTags", "group": "group"}.get(action)
        if field is None:
            raise ValueError("Choose tag, untag or group.")
        tool, params = "hub_organize", {"projects": [ref], field: value if action == "group" else [value]}
    else:
        raise ValueError("Unknown catalog operation or incorrect argument count.")

    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": params}}
    host = ROOT / "HubCli.exe"
    command = [str(host)] if (ROOT / ".installed").is_file() and host.is_file() else [python, "-I", str(ROOT / "hub.py")]
    result = subprocess.run([*command, "--data", str(data), "mcp", "--catalog-only"],
                            input=json.dumps(request) + "\n", capture_output=True, encoding="utf-8", timeout=45,
                            check=False)
    if result.returncode:
        raise RuntimeError("Project Hub could not read the host registry.")
    reply = json.loads(result.stdout)
    payload = reply.get("result", {})
    if payload.get("isError"):
        return 422, {"error": payload["content"][0]["text"]}
    if "structuredContent" not in payload:
        raise RuntimeError("Unexpected host registry response.")
    value = payload["structuredContent"]
    if operation == "find":
        rows = value["items"]
        keys = ("ref", "name", "path", "group", "groupName", "tags", "exists")
        value = {"total": len(rows), "items": [{k: row[k] for k in keys} for row in rows[:50]]}
    return 200, value


@contextmanager
def session(python, data):
    token = secrets.token_hex(32)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def setup(self):
            super().setup()
            self.connection.settimeout(8)

        def do_POST(self):
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 16384:
                    self.send_error(413)
                    return
                raw = self.rfile.read(size)
                if self.path != "/catalog":
                    self.send_error(404)
                    return
                if not hmac.compare_digest(self.headers.get("Authorization", "").encode("utf-8"), ("Bearer " + token).encode()):
                    self.send_error(403)
                    return
                msg = json.loads(raw)
                if not isinstance(msg, dict) or not isinstance(msg.get("operation"), str):
                    raise TypeError("Invalid request.")
                status, result = _catalog_request(python, data, msg["operation"], msg.get("args"))
            except (TypeError, ValueError) as exc:
                status, result = 400, {"error": str(exc)}
            except (OSError, RuntimeError, subprocess.TimeoutExpired):
                status, result = 503, {"error": "Host catalog unavailable. Read the project again before retrying a change."}
            body = json.dumps(result, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.daemon_threads = False
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield {"port": server.server_port, "token": token}
        finally:
            server.shutdown()
            thread.join()


def _local_docker(deployment):
    if os.name != "nt" or deployment.type != "docker" or deployment.container_runtime != "docker":
        return False
    host = os.environ.get("DOCKER_HOST", "")
    if not host or os.environ.get("DOCKER_CONTEXT"):
        result = subprocess.run(["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
                                capture_output=True, text=True, timeout=10, check=False)
        host = result.stdout.strip() if result.returncode == 0 else ""
    return host.replace("\\", "/").lower().startswith("npipe:////./pipe/")


def run(config, run_class, python, data):
    """Used by the installed native run entry, including the SWE-agent desktop frontend."""
    from sweagent.utils.config import load_environment_variables

    # SWE-agent can select a different Docker endpoint through its own .env file.
    load_environment_variables(config.env_var_path)
    if not _local_docker(config.env.deployment):
        return run_class.from_config(config).run()

    from sweagent.environment.hooks.abstract import EnvHook

    # Revalidate to regenerate SWE-agent's cached function schemas and prompt docs.
    for agent in getattr(config.agent, "agent_configs", [config.agent]):
        tools = agent.tools
        settings = tools.model_dump()
        if not any(Path(item["path"]).resolve() == BUNDLE for item in settings["bundles"]):
            settings["bundles"].append({"path": BUNDLE})
        agent.tools = type(tools).model_validate(settings)
        if CATALOG_GUIDE not in agent.templates.system_template:
            agent.templates.system_template += "\n\n" + CATALOG_GUIDE
    runner = run_class.from_config(config)
    with session(python, data) as connection:
        class CatalogHook(EnvHook):
            def on_environment_startup(self):
                runner.env.write_file(SESSION_FILE, json.dumps(connection))

        runner.env.add_hook(CatalogHook())
        return runner.run()
