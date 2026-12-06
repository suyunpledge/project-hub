"""Container-side client for the current SWE-agent session."""
import http.client
import json
import sys
from pathlib import Path


def main():
    try:
        session = json.loads(Path("/root/.project-hub-session.json").read_text("utf-8"))
        conn = http.client.HTTPConnection("host.docker.internal", session["port"], timeout=55)
        try:
            body = json.dumps({"operation": sys.argv[1], "args": sys.argv[2:]}).encode("utf-8")
            conn.request("POST", "/catalog", body=body, headers={
                "Authorization": "Bearer " + session["token"], "Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status in (401, 403):
                print("Project Hub session expired. Start a new local SWE-agent run.", file=sys.stderr)
                return 2
            print(response.read().decode("utf-8"))
            return 0 if response.status == 200 else 2
        finally:
            conn.close()
    except (KeyError, ValueError, OSError, http.client.HTTPException):
        print("Cannot reach the host Project Hub. Check Docker Desktop and start a new SWE-agent run. "
              "Look up the project before retrying changes.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
