"""Command line: python -m selfheal <command> [--dir DIR]

  init      write a starter selfheal.json
  start     launch worker, observer and healer (safe to repeat: never starts a second copy)
  status    show the three processes, steps and open tickets
  stop      stop observer and healer (the worker is left running)
  bless F   make file F the good copy (optionally --tests "cmd" that must pass first)
  restore F deliberately restore protected file F from its good copy
  worker | observer | healer   run one role in the foreground (what `start` launches)"""
import argparse, json, os, signal, sys

from . import core, roles
from .core import Paths, load, alive, launch, age, find_pids

STARTER = {"cwd": ".", "protect": [], "worker_quiet_seconds": 1800,
           "steps": [{"name": "example", "cmd": "echo hello", "must_contain": "hello", "timeout": 60}]}


def cmd_status(paths):
    t = roles.tickets(paths); st = load(paths.state, {"steps": {}}); cfg = roles.read_config(paths)
    for r in core.ROLES: print("%-9s alive=%-5s %s" % (r, alive(r, paths), "" if r == "worker" else "heartbeat=%ds ago" % min(int(age(paths, r)), 99999)))
    for s in cfg["steps"]:
        r = st["steps"].get(s["name"], {}); print("  step %-24s %-9s tries=%s %s" % (s["name"], r.get("status", "pending"), r.get("tries", 0), r.get("last", "")[:60]))
    print("open tickets: %d | closed: %d" % (len(t["open"]), len(t["closed"])))
    for k, v in t["open"].items(): print("  OPEN %s [%s] heals=%d: %s" % (k, v.get("state"), v.get("heals", 0), v["why"][:90]))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="selfheal", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["init", "start", "status", "stop", "bless", "restore", "worker", "observer", "healer"])
    ap.add_argument("file", nargs="?"); ap.add_argument("--dir", default=".selfheal"); ap.add_argument("--tests", default="")
    a = ap.parse_args(argv); paths = Paths(a.dir)
    if a.command == "init":
        if os.path.exists(paths.config): print("already exists:", paths.config); return 1
        core.save(paths.config, STARTER); print("wrote", paths.config); return 0
    if a.command in ("worker", "observer", "healer"): getattr(roles, a.command)(paths); return 0
    if a.command == "status": cmd_status(paths); return 0
    if a.command == "start":
        for r in core.ROLES: print(r, "already running" if alive(r, paths) else "started pid %s" % (launch(r, paths) or "FAILED"))
        return 0
    if a.command == "stop":
        for r in ("observer", "healer"):
            for p in find_pids(r, paths.dir): roles._kill(p)
        print("observer and healer stopped (the worker is left running)"); return 0
    cfg = roles.read_config(paths)
    if not a.file: print("a file is required"); return 2
    ok, note = roles.bless(paths, cfg, a.file, a.tests or None) if a.command == "bless" else roles.restore(paths, cfg, a.file)
    print(note); return 0 if ok else 1


if __name__ == "__main__": sys.exit(main())
