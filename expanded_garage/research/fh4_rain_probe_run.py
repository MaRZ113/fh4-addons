"""Attach to the running FH4, load fh4_rain_probe.js and run a stage.

python fh4_rain_probe_run.py scan            -> read-only scan, prints functions referencing the probe strings
python fh4_rain_probe_run.py hook SECONDS    -> scan + hooks, waits, prints call counts and argument dumps
Output JSON goes to stdout and to fh4_rain_probe.<stage>.json next to the working directory."""
import json
import sys
import time
from pathlib import Path

import frida

stage = sys.argv[1] if len(sys.argv) > 1 else "scan"
wait = float(sys.argv[2]) if len(sys.argv) > 2 else 10.0
source = (Path(__file__).with_name("fh4_rain_probe.js")).read_text(encoding="utf-8")

messages = []


def on_message(msg, data):
    messages.append(msg)
    if msg.get("type") == "error":
        print("SCRIPT ERROR", msg.get("description"), msg.get("stack"), file=sys.stderr)


session = frida.attach("ForzaHorizon4.exe")
script = session.create_script(source)
script.on("message", on_message)
script.load()
try:
    t = time.time()
    if stage == "scan":
        result = script.exports_sync.scan()
    else:
        script.exports_sync.stage("hook")
        time.sleep(wait)
        result = script.exports_sync.report()
    out = {"stage": stage, "seconds": round(time.time() - t, 1), "result": result,
           "messages": [m.get("payload") for m in messages if m.get("type") == "send"]}
    text = json.dumps(out, indent=1)
    Path(f"fh4_rain_probe.{stage}.json").write_text(text, encoding="utf-8")
    print(text[:20000])
finally:
    try:
        script.unload()
    finally:
        session.detach()
