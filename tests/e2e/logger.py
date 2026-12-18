import json, sys, time, os
label = sys.argv[1]
raw = sys.stdin.read()
try:
    d = json.loads(raw)
except Exception:
    d = {"_raw_len": len(raw)}
for k in ("compact_summary", "custom_instructions"):
    if isinstance(d.get(k), str):
        d[k] = "<redacted len=%d>" % len(d[k])
rec = {"t": time.time(), "label": label, "env_cols": os.environ.get("COLUMNS"), "payload": d}
with open(os.environ["EXP_LOG"], "a") as f:
    f.write(json.dumps(rec) + "\n")
if label == "statusline":
    print("EXP-STATUS")
