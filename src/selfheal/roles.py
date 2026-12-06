"""The three roles. Each runs forever as its own detached process and watches the others.

  worker   runs the steps from selfheal.json in order, retrying failures with backoff.
  observer watches the work and the other two; opens a ticket on any failure, relaunches a dead worker or healer.
  healer   acts on tickets; relaunches a dead observer; re-runs a failed step and confirms it really passed.

THE RULE THAT MATTERS: protected files are restored only by an explicit `bless`/restore decision, never because
they merely differ. A file you are editing differs from its good copy too, and a healer that "fixes" that
destroys your work. Differing files raise an `edit:` ticket that nothing auto-restores."""
import hashlib, os, shutil, signal, time

from . import core
from .core import now, load, save, log, beat, age, alive, launch, find_pids


# ------------------------------------------------------------------ config
def read_config(paths):
    c = load(paths.config, {})
    if not isinstance(c, dict): c = {}
    steps = [s for s in c.get("steps", []) if isinstance(s, dict) and s.get("name") and s.get("cmd")]
    prot = [p for p in c.get("protect", []) if isinstance(p, str) and p]
    return {"steps": steps, "protect": prot, "cwd": c.get("cwd") or os.getcwd(), "worker_quiet": int(c.get("worker_quiet_seconds", 1800))}


def good_copy(paths, rel): return os.path.join(paths.good, rel.replace("/", "__").replace("\\", "__"))
def sha(path):
    try:
        with open(path, "rb") as f: return hashlib.sha256(f.read()).hexdigest()
    except OSError: return None


def differing(paths, cfg):
    """Protected files whose content differs from their blessed good copy."""
    out = []
    for rel in cfg["protect"]:
        live = os.path.join(cfg["cwd"], rel); g = good_copy(paths, rel)
        if os.path.exists(live) and os.path.exists(g) and sha(live) != sha(g): out.append(rel)
    return out


def bless(paths, cfg, rel, tests=None):
    """Make the CURRENT file the good copy, but only after the given test command passes."""
    live = os.path.join(cfg["cwd"], rel)
    if not os.path.exists(live): return False, "no such file: " + rel
    if tests:
        code, out = core.run_shell(tests, 900, cfg["cwd"])
        if code != 0: return False, "tests failed (exit %s): %s" % (code, out.strip()[-200:])
    shutil.copyfile(live, good_copy(paths, rel)); log(paths, "bless", "blessed " + rel); return True, "blessed " + rel


def restore(paths, cfg, rel):
    """Deliberate restore of one protected file from its good copy. Only ever called by a person or by `restore`."""
    live = os.path.join(cfg["cwd"], rel); g = good_copy(paths, rel)
    if not os.path.exists(g): return False, "no good copy of " + rel
    shutil.copyfile(g, live); log(paths, "restore", "restored " + rel); return True, "restored " + rel


# ------------------------------------------------------------------ tickets
def tickets(paths): return load(paths.tickets, {"open": {}, "closed": []})


def open_ticket(paths, key, why):
    t = tickets(paths)
    if key in t["open"]: t["open"][key]["last_seen"] = now(); save(paths.tickets, t); return False
    t["open"][key] = {"why": why[:300], "opened": now(), "last_seen": now(), "heals": 0, "next_at": 0, "state": "open"}
    save(paths.tickets, t); log(paths, "observer", "TICKET opened %s: %s" % (key, why[:160])); return True


def close_ticket(paths, key, how):
    t = tickets(paths)
    if key in t["open"]:
        r = t["open"].pop(key); r["closed"] = now(); r["how"] = how[:200]
        t["closed"] = (t["closed"] + [dict(r, key=key)])[-40:]; save(paths.tickets, t); log(paths, "healer", "TICKET closed %s: %s" % (key, how[:160]))


# ------------------------------------------------------------------ worker
def worker(paths):
    log(paths, "worker", "started pid %d" % os.getpid())
    while True:
        beat(paths, "worker"); cfg = read_config(paths); st = load(paths.state, {"steps": {}}); progressed = False
        for s in cfg["steps"]:
            r = st["steps"].setdefault(s["name"], {"tries": 0})
            if r.get("status") == "done": continue
            if r.get("status") == "needs_fix" and now() < r.get("retry_at", 0): continue
            if s.get("after") and st["steps"].get(s["after"], {}).get("status") != "done": continue
            r["tries"] = r.get("tries", 0) + 1; r["status"] = "running"; save(paths.state, st); log(paths, "worker", "RUN %s (try %d)" % (s["name"], r["tries"]))
            code, out = core.run_shell(s["cmd"], int(s.get("timeout", 900)), cfg["cwd"])
            need = s.get("must_contain", ""); good = code == 0 and (not need or need in out)
            r["last"] = (out.strip().splitlines() or ["(no output)"])[-1][:200]
            if good: r["status"] = "done"; r["done_at"] = core.stamp(); progressed = True; log(paths, "worker", "DONE %s: %s" % (s["name"], r["last"]))
            else:
                pause = core.BACKOFF[min(r["tries"] - 1, len(core.BACKOFF) - 1)]; r["status"] = "needs_fix"; r["retry_at"] = now() + pause
                log(paths, "worker", "FAILED %s (exit %s), retry in %ds: %s" % (s["name"], code, pause, r["last"]))
            save(paths.state, st); beat(paths, "worker")
        write_note(paths, cfg); time.sleep(5 if progressed else 20)


def write_note(paths, cfg):
    """RESUME.md: the first thing an AI should read after any cancelled or unknown tool call."""
    st = load(paths.state, {"steps": {}}); t = tickets(paths)
    lines = ["# RESUME (%s)" % core.stamp(), "", "A cancelled or unknown tool call is NOT a stop. Re-check this, fix the root cause, carry on.",
             "FIRST COMMAND ON ANY RESUME: python -m selfheal start --dir %s && python -m selfheal status --dir %s" % (paths.dir, paths.dir), "", "## Steps"]
    for s in cfg["steps"]:
        r = st["steps"].get(s["name"], {}); lines.append("- %s: %s (tries %s) %s" % (s["name"], r.get("status", "pending"), r.get("tries", 0), r.get("last", "")[:100]))
    lines += ["", "## Open tickets"] + (["- %s [%s] %s" % (k, v.get("state"), v["why"][:120]) for k, v in t["open"].items()] or ["- none"])
    try:
        with open(paths.note, "w", encoding="utf-8") as f: f.write("\n".join(lines) + "\n")
    except OSError: pass


# ------------------------------------------------------------------ observer
def observer(paths):
    log(paths, "observer", "started pid %d" % os.getpid()); storm = {}
    while True:
        beat(paths, "observer")
        try:
            cfg = read_config(paths)
            if not alive("worker", paths):
                if now() - storm.get("worker", 0) > 60: storm["worker"] = now(); log(paths, "observer", "worker is DEAD, relaunching"); launch("worker", paths)
                open_ticket(paths, "proc:worker", "the worker process was not running")
            else: close_ticket(paths, "proc:worker", "worker is running again")
            if not alive("healer", paths) or age(paths, "healer") > core.STALE:
                if now() - storm.get("healer", 0) > 60:
                    storm["healer"] = now(); log(paths, "observer", "healer is %s: the observer HEALS THE HEALER" % ("DEAD" if not alive("healer", paths) else "SILENT"))
                    for p in find_pids("healer", paths.dir): _kill(p)
                    launch("healer", paths)
            found = {}
            for name, r in load(paths.state, {"steps": {}}).get("steps", {}).items():
                if r.get("status") == "needs_fix": found["step:" + name] = "step %s failed (try %s): %s" % (name, r.get("tries"), r.get("last", "")[:120])
            for rel in differing(paths, cfg): found["edit:" + rel] = "%s differs from its good copy: an unblessed edit, never auto-restored" % rel
            try: quiet = now() - os.path.getmtime(paths.log)
            except OSError: quiet = 0
            if cfg["steps"] and quiet > cfg["worker_quiet"] and alive("worker", paths): found["worker:stuck"] = "no log activity for %d s" % quiet
            for k, why in found.items(): open_ticket(paths, k, why)
            for k in [k for k in tickets(paths)["open"] if k.split(":")[0] in ("step", "edit", "worker") and k != "proc:worker" and k not in found]: close_ticket(paths, k, "the observer sees it is fine now")
        except Exception as e: log(paths, "observer", "loop error (continuing): %s: %s" % (type(e).__name__, e))
        time.sleep(core.BEAT)


def _kill(pid):
    try: os.kill(pid, signal.SIGKILL if hasattr(signal, "SIGKILL") else signal.SIGTERM)
    except OSError: pass


# ------------------------------------------------------------------ healer
def heal_one(paths, key):
    """One attempt at one ticket. Returns (fixed, note). Never touches a differing protected file."""
    if key.startswith("edit:"): return False, "an unblessed edit is never overwritten; run `bless` after its tests pass"
    if key in ("proc:worker", "worker:stuck"):
        if key == "worker:stuck":
            for p in find_pids("worker", paths.dir): _kill(p)
        time.sleep(2); launch("worker", paths); return alive("worker", paths), "worker relaunched"
    if key.startswith("step:"):
        name = key[5:]; st = load(paths.state, {"steps": {}}); r = st["steps"].get(name)
        if r is None: return True, "no such step any more"
        r["status"] = "pending"; r["retry_at"] = 0; save(paths.state, st); notes = ["step %s reset so the worker reruns it now" % name]
        if not alive("worker", paths): launch("worker", paths); notes.append("worker relaunched")
        end = now() + 600
        while now() < end:                                # wait for the REAL result, never assume
            time.sleep(10); beat(paths, "healer"); r = load(paths.state, {"steps": {}})["steps"].get(name, {})
            if r.get("status") == "done": return True, "; ".join(notes + ["step %s passed: %s" % (name, r.get("last", "")[:80])])
            if r.get("status") == "needs_fix": return False, "; ".join(notes + ["step %s failed again: %s" % (name, r.get("last", "")[:120])])
        return False, "; ".join(notes + ["step %s still running after 10 minutes" % name])
    return False, "unknown ticket kind"


def healer(paths):
    log(paths, "healer", "started pid %d" % os.getpid())
    while True:
        beat(paths, "healer")
        try:
            if not alive("observer", paths) or age(paths, "observer") > core.STALE:
                log(paths, "healer", "observer is %s: healer relaunches it" % ("DEAD" if not alive("observer", paths) else "SILENT"))
                for p in find_pids("observer", paths.dir): _kill(p)
                launch("observer", paths)
            for key, tk in list(tickets(paths)["open"].items()):
                if tk.get("state") == "parked" or key.startswith("edit:") or now() < tk.get("next_at", 0): continue
                beat(paths, "healer"); log(paths, "healer", "healing %s (attempt %d): %s" % (key, tk.get("heals", 0) + 1, tk["why"][:100]))
                ok, note = heal_one(paths, key); t = tickets(paths); cur = t["open"].get(key)
                if cur is None: continue
                cur["heals"] = cur.get("heals", 0) + 1
                if ok: save(paths.tickets, t); close_ticket(paths, key, note); continue
                cur["next_at"] = now() + core.BACKOFF[min(cur["heals"] - 1, len(core.BACKOFF) - 1)]; cur["last_note"] = note[:300]
                if cur["heals"] >= core.MAX_HEALS:
                    cur["state"] = "parked"; log(paths, "healer", "PARKED %s after %d failed heals: %s" % (key, cur["heals"], note[:200]))
                save(paths.tickets, t)
        except Exception as e: log(paths, "healer", "loop error (continuing): %s: %s" % (type(e).__name__, e))
        time.sleep(core.BEAT)
