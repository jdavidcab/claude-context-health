"""Drive an interactive claude session through a pty. Usage: drive.py <script.json>
script: {"args": [...], "env": {...}, "cwd": "...", "steps": [["sleep", s] | ["type", text] | ["key", "\r"] | ["wait", label, field, value, timeout]]}"""
import json, os, pty, sys, time, threading, select
spec = json.load(open(sys.argv[1]))
log = os.environ["EXP_LOG"]
def count_matching(label, field, value):
    n = 0
    if not os.path.exists(log): return 0
    for line in open(log):
        r = json.loads(line)
        if r["label"] != label: continue
        if field and r["payload"].get(field) != value: continue
        n += 1
    return n
pid, fd = pty.fork()
if pid == 0:
    os.chdir(spec["cwd"])
    env = dict(os.environ); env.update(spec.get("env", {})); env["COLUMNS"] = "120"; env["LINES"] = "40"
    os.execvpe(spec["args"][0], spec["args"], env)
import fcntl, termios, struct
fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
out = open(os.environ.get("EXP_SCREEN", "/dev/null"), "ab")
stop = False
def drain():
    while not stop:
        r, _, _ = select.select([fd], [], [], 0.2)
        if r:
            try: data = os.read(fd, 65536)
            except OSError: break
            if not data: break
            out.write(data); out.flush()
threading.Thread(target=drain, daemon=True).start()
for step in spec["steps"]:
    kind = step[0]
    if kind == "sleep": time.sleep(step[1])
    elif kind == "type":
        for ch in step[1]:
            os.write(fd, ch.encode()); time.sleep(0.02)
        time.sleep(0.5); os.write(fd, b"\r")
    elif kind == "key": os.write(fd, step[1].encode())
    elif kind == "waitcmd":
        import subprocess as sp
        deadline = time.time() + step[2]
        while time.time() < deadline and sp.run(step[1], shell=True).returncode != 0:
            time.sleep(1)
    elif kind == "wait":
        _, label, field, value, n, timeout = step
        deadline = time.time() + timeout
        while time.time() < deadline and count_matching(label, field, value) < n:
            time.sleep(0.5)
        if count_matching(label, field, value) < n:
            print("TIMEOUT waiting", label, field, value, n, file=sys.stderr)
    print("done step", step[:2], file=sys.stderr)
time.sleep(2)
stop = True
try: os.kill(pid, 15)
except Exception: pass
os.waitpid(pid, 0)
