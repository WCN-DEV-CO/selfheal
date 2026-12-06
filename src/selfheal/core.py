"""Shared helpers: config, state files, heartbeats, tickets, and exact process matching.

Everything lives in one WORKDIR (default ./.selfheal). Nothing here talks to a network or reads secrets."""
import json, os, subprocess, sys, time

ROLES = ("worker", "observer", "healer")
BEAT = 15            # seconds between heartbeats
STALE = 75           # a heartbeat older than this means the process is dead or stuck
MAX_HEALS = 5        # failed heals of one ticket before it is parked for a human
BACKOFF = (30, 60, 120, 300, 600)


def now(): return time.time()
def stamp(): return time.strftime("%Y-%m-%d %H:%M:%S")


class Paths:
    """Every file the system touches, all inside one folder."""
    def __init__(self, workdir):
        self.dir = os.path.abspath(workdir); os.makedirs(self.dir, exist_ok=True)
        j = lambda n: os.path.join(self.dir, n)
        self.config, self.state, self.tickets = j("selfheal.json"), j("state.json"), j("tickets.json")
        self.log, self.note, self.good = j("selfheal.log"), j("RESUME.md"), j("good")
        os.makedirs(self.good, exist_ok=True)

    def hb(self, role): return os.path.join(self.dir, "hb_" + role)


def load(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f: return json.load(f)
    except Exception: return default


def save(path, data):
    """Atomic: write a unique temp file, then replace. A crash mid-write never leaves a half file."""
    tmp = "%s.%d.tmp" % (path, os.getpid())
    try:
        with open(tmp, "w", encoding="utf-8") as f: json.dump(data, f, indent=1)
        os.replace(tmp, path); return True
    except OSError:
        try: os.remove(tmp)
        except OSError: pass
        return False


def log(paths, who, msg):
    try:
        with open(paths.log, "a", encoding="utf-8") as f: f.write("%s [%s] %s\n" % (stamp(), who, msg))
    except OSError: pass


def beat(paths, role):
    try:
        with open(paths.hb(role), "w") as f: f.write(str(now()))
    except OSError: pass


def age(paths, role):
    try:
        with open(paths.hb(role)) as f: return now() - float(f.read())
    except Exception: return 1e9


def run_shell(cmd, timeout, cwd=None):
    """Run one command. Returns (exit code, last 2500 chars of output). Never raises."""
    try:
        p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout, cwd=cwd)
        return p.returncode, (p.stdout + p.stderr)[-2500:]
    except subprocess.TimeoutExpired: return -9, "TIMED OUT after %ds" % timeout
    except Exception as e: return -1, "%s: %s" % (type(e).__name__, e)


def find_pids(role, workdir):
    """Process ids that really ARE `python -m selfheal <role> --dir <workdir>`.

    Matching "the words appear somewhere in the command line" is unsafe: the shell running the check contains
    the same words and matches itself. So this reads each process's argv and requires the exact shape."""
    want = os.path.abspath(workdir); out = []
    if not os.path.isdir("/proc"): return _find_pids_ps(role, want)
    for d in os.listdir("/proc"):
        if not d.isdigit() or int(d) == os.getpid(): continue
        try:
            with open("/proc/%s/cmdline" % d, "rb") as f: words = [w for w in f.read().decode("utf-8", "replace").split("\0") if w]
        except OSError: continue
        if _is_role(words, role, want): out.append(int(d))
    return out


def _is_role(words, role, workdir):
    """True when argv is exactly: <python> [-u] -m selfheal <role> --dir <workdir>."""
    if not words or not os.path.basename(words[0]).startswith("python"): return False
    rest = [w for w in words[1:] if w != "-u"]
    return len(rest) >= 5 and rest[:3] == ["-m", "selfheal", role] and rest[3] == "--dir" and os.path.abspath(rest[4]) == workdir


def _find_pids_ps(role, workdir):
    """Fallback for systems without /proc (macOS): same exact-argv rule using ps."""
    try: out = subprocess.run(["ps", "-axo", "pid=,args="], capture_output=True, text=True, timeout=10).stdout
    except Exception: return []
    found = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) > 1 and parts[0].isdigit() and int(parts[0]) != os.getpid() and _is_role(parts[1:], role, workdir): found.append(int(parts[0]))
    return found


def alive(role, paths): return bool(find_pids(role, paths.dir))


def _spawn_detached(cmd, out, env):
    """Double fork, so the daemon is re-parented to init and is NEVER our child. Otherwise a daemon that later dies stays a zombie
    until we exit, and a launcher that runs for days (the observer and healer relaunch each other) would collect them without limit."""
    pid = os.fork()
    if pid == 0:                                       # first child
        try:
            os.setsid()
            if os.fork() != 0: os._exit(0)             # first child exits at once; the grandchild is orphaned onto init
            devnull = os.open(os.devnull, os.O_RDONLY); os.dup2(devnull, 0); os.dup2(out.fileno(), 1); os.dup2(out.fileno(), 2)
            os.execve(cmd[0], cmd, env)
        except BaseException: pass
        finally: os._exit(127)
    os.waitpid(pid, 0)                                 # reap the first child immediately


def launch(role, paths):
    """Start one role detached from this process. Returns its pid or 0. Never starts a second copy."""
    if alive(role, paths): return 0
    cmd = [sys.executable, "-u", "-m", "selfheal", role, "--dir", paths.dir]
    pkg_parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))          # the folder that CONTAINS the selfheal package
    env = dict(os.environ); env["PYTHONPATH"] = os.pathsep.join([pkg_parent] + [x for x in env.get("PYTHONPATH", "").split(os.pathsep) if x])          # so the child finds it when run from a clone, not only after pip install
    kw = {"stdin": subprocess.DEVNULL, "stderr": subprocess.STDOUT, "env": env}
    if os.name == "nt": kw["creationflags"] = 0x00000008 | 0x00000200          # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else: kw["start_new_session"] = True
    with open(os.path.join(paths.dir, role + ".out"), "ab") as out:          # the child keeps its own copy; closing ours stops a file handle leaking on every launch
        if os.name == "nt": subprocess.Popen(cmd, cwd=os.getcwd(), stdout=out, **kw)          # Windows has no zombies, and DETACHED_PROCESS already separates it
        else: _spawn_detached(cmd, out, kw["env"])
    time.sleep(2); p = find_pids(role, paths.dir)
    log(paths, "launch", "launched %s -> %s" % (role, p or "FAILED to appear")); return p[0] if p else 0
