"""Write demo/demo.json, the data of the read-only demo build (`npm run build:demo`).

Run it in a project directory, after building some of it:

    python webui/scripts/snapshot.py [COMMAND ...]

Each COMMAND (an `xflow` command line) runs through the web backend first, so the demo
shows jobs and their output. Paths under the project root are shown as ~/<project name>.
"""
import json
import sys
import time
from pathlib import Path

import pycrossflow
from pycrossflow.web import App

app = App(pycrossflow.load())
app.sync = True   # state() waits for the background plan
for line in sys.argv[1:]:
    try:
        n = app.command(line).get("job")
    except pycrossflow.FlowError as e:
        print(f"{line}: {e}", file=sys.stderr)
        continue
    while n and next(j for j in app.jobs if j.n == n).status == "running":
        time.sleep(0.05)

state = app.state()
data = {
    "describe": app.flow.describe(),
    "state": state,
    "nodes": {n["id"]: app.node(n["id"]) for n in state["nodes"]},
    "logs": {n["id"]: app.log(n["id"], None, 0)["text"] for n in state["nodes"]},
    "jobLogs": {str(j.n): app.log(None, str(j.n), 0)["text"] for j in app.jobs if j.action_log},
}
root = str(app.flow.root)
text = json.dumps(data, default=str).replace(root, f"~/{app.flow.root.name}")
out = Path(__file__).resolve().parents[1] / "demo" / "demo.json"
out.parent.mkdir(exist_ok=True)
out.write_text(text)
print(f"wrote {out} ({len(text) // 1024} KB, {len(state['nodes'])} nodes, {len(app.jobs)} jobs)")
