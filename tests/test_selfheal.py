"""Tests for selfheal. Standard library only: run with `python -m unittest discover -s tests -v`.

Unit tests cover pure logic. The integration tests start REAL detached processes in a temp folder and kill them,
because a self-healing tool that is only tested in theory is not worth gifting to anyone."""
import json, os, signal, sys, tempfile, time, unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from selfheal import core, roles                                   # noqa: E402
from selfheal.__main__ import main                                 # noqa: E402


def read(path):
    with open(path, "r", encoding="utf-8") as f: return f.read()


def write(path, text):
    with open(path, "w", encoding="utf-8") as f: f.write(text)


def workspace():
    root = tempfile.mkdtemp(prefix="selfheal_test_"); work = os.path.join(root, "work"); os.makedirs(work)
    return root, work, core.Paths(os.path.join(root, "sh"))


def write_config(paths, cwd, steps=None, protect=None, **extra):
    core.save(paths.config, dict({"cwd": cwd, "steps": steps or [], "protect": protect or []}, **extra))


def kill_all(paths):
    for r in core.ROLES:
        for p in core.find_pids(r, paths.dir):
            try: os.kill(p, signal.SIGKILL)
            except OSError: pass


def wait_for(cond, secs, step=0.5):
    end = time.time() + secs
    while time.time() < end:
        if cond(): return True
        time.sleep(step)
    return False


class TestCore(unittest.TestCase):
    def test_save_is_atomic_and_load_survives_damage(self):
        root, _, p = workspace(); path = os.path.join(p.dir, "x.json")
        self.assertTrue(core.save(path, {"a": 1})); self.assertEqual(core.load(path, None), {"a": 1})
        self.assertEqual([f for f in os.listdir(p.dir) if f.endswith(".tmp")], [], "no temp file is left behind")
        write(path, "{broken"); self.assertEqual(core.load(path, "fallback"), "fallback", "a damaged file loads as the default, never raises")
        self.assertEqual(core.load(os.path.join(p.dir, "missing.json"), 5), 5)

    def test_heartbeat_age(self):
        _, _, p = workspace(); self.assertGreater(core.age(p, "worker"), 1e8, "no heartbeat means very old")
        core.beat(p, "worker"); self.assertLess(core.age(p, "worker"), 2)

    def test_run_shell_reports_exit_output_and_timeout(self):
        self.assertEqual(core.run_shell("echo hi", 10)[0], 0); self.assertIn("hi", core.run_shell("echo hi", 10)[1])
        code, out = core.run_shell("exit 3", 10); self.assertEqual(code, 3)
        code, out = core.run_shell("sleep 5", 1); self.assertEqual(code, -9); self.assertIn("TIMED OUT", out)
        self.assertEqual(core.run_shell("echo x", 10, cwd=tempfile.gettempdir())[0], 0)

    def test_run_shell_never_raises_on_a_bad_directory(self):
        code, out = core.run_shell("echo x", 5, cwd="/definitely/not/a/dir"); self.assertEqual(code, -1); self.assertTrue(out)


class TestProcessMatching(unittest.TestCase):
    """The matcher must accept ONLY the exact command shape. A substring match caught its own shell once."""
    def test_exact_shape_is_accepted(self):
        d = os.path.abspath("/tmp/x")
        self.assertTrue(core._is_role(["python3", "-m", "selfheal", "healer", "--dir", d], "healer", d))
        self.assertTrue(core._is_role(["/usr/bin/python3.11", "-u", "-m", "selfheal", "healer", "--dir", d], "healer", d), "a -u flag and a full python path are fine")

    def test_lookalikes_are_rejected(self):
        d = os.path.abspath("/tmp/x"); good = ["python3", "-m", "selfheal", "healer", "--dir", d]
        self.assertFalse(core._is_role(["bash", "-c", "python3 -m selfheal healer --dir " + d], "healer", d), "a shell containing the words is not the process")
        self.assertFalse(core._is_role(["python3", "-c", "x", "-m", "selfheal", "healer", "--dir", d], "healer", d))
        self.assertFalse(core._is_role(good, "observer", d), "another role is not this role")
        self.assertFalse(core._is_role(good, "healer", os.path.abspath("/tmp/y")), "another work folder is not this one")
        self.assertFalse(core._is_role(["grep", "selfheal", "healer", "--dir", d], "healer", d))
        self.assertFalse(core._is_role([], "healer", d)); self.assertFalse(core._is_role(["python3"], "healer", d))
        self.assertFalse(core._is_role(["node", "-m", "selfheal", "healer", "--dir", d], "healer", d), "the program must be python")

    def test_a_decoy_process_with_the_words_is_not_found(self):
        import subprocess
        _, _, p = workspace()
        decoy = subprocess.Popen(["bash", "-c", "sleep 20 # python3 -m selfheal healer --dir %s" % p.dir]); time.sleep(0.5)
        try: self.assertNotIn(decoy.pid, core.find_pids("healer", p.dir))
        finally: decoy.kill(); decoy.wait()          # reap it: an unwaited child is a zombie of the test process

    def test_this_test_process_is_never_returned(self):
        _, _, p = workspace(); self.assertNotIn(os.getpid(), core.find_pids("worker", p.dir))


def proc_state(pid):
    """(state letter, parent pid) from /proc, or None. Linux only."""
    try:
        with open("/proc/%d/stat" % pid) as f: rest = f.read().rsplit(")", 1)[1].split()
        return rest[0], int(rest[1])
    except (OSError, IndexError, ValueError): return None


@unittest.skipUnless(os.path.isdir("/proc") and hasattr(os, "fork"), "needs Linux /proc and fork")
class TestLaunchHygiene(unittest.TestCase):
    """Things a launcher that runs for days must get right, or it slowly dies."""
    def setUp(self):
        self.root, self.work, self.p = workspace(); write_config(self.p, self.work); self.addCleanup(kill_all, self.p)

    def test_the_daemon_is_not_our_child_so_it_can_never_become_our_zombie(self):
        def my_zombies(): return {d for d in os.listdir("/proc") if d.isdigit() and (proc_state(int(d)) or ("", 0)) == ("Z", os.getpid())}
        before = my_zombies()          # other tests may have left their own; only NEW ones caused by this launch count
        pid = core.launch("worker", self.p); self.assertTrue(pid, "the worker did not start")
        state = proc_state(pid); self.assertIsNotNone(state); self.assertNotEqual(state[1], os.getpid(), "the daemon is our child, so it would become a zombie when it dies")
        os.kill(pid, signal.SIGKILL); time.sleep(1)
        self.assertEqual(my_zombies() - before, set(), "a dead daemon left a zombie in the launching process")

    def test_the_child_finds_the_package_without_pythonpath(self):
        old = os.environ.pop("PYTHONPATH", None)
        try: pid = core.launch("worker", self.p)
        finally:
            if old is not None: os.environ["PYTHONPATH"] = old
        self.assertTrue(pid, "the launched process could not import selfheal: " + (read(os.path.join(self.p.dir, "worker.out")) if os.path.exists(os.path.join(self.p.dir, "worker.out")) else ""))

    def test_launching_does_not_leak_file_descriptors(self):
        def fds(): return len(os.listdir("/proc/self/fd"))
        core.launch("worker", self.p); before = fds()
        for _ in range(4):
            for pid in core.find_pids("worker", self.p.dir): os.kill(pid, signal.SIGKILL)
            time.sleep(0.5); core.launch("worker", self.p)
        self.assertLessEqual(fds(), before + 1, "every launch leaked a file descriptor")

    def test_a_launch_that_cannot_start_reports_zero_and_logs_it(self):
        bad = core.Paths(os.path.join(self.root, "sh2")); real = sys.executable
        try:
            sys.executable = "/definitely/not/python"; self.assertEqual(core.launch("worker", bad), 0)
        finally: sys.executable = real
        self.assertIn("FAILED to appear", read(bad.log))


class TestConfigAndFiles(unittest.TestCase):
    def test_config_drops_malformed_steps_and_protects(self):
        root, work, p = workspace()
        core.save(p.config, {"cwd": work, "steps": [{"name": "ok", "cmd": "echo 1"}, {"name": "no cmd"}, {"cmd": "no name"}, "junk", 5], "protect": ["a.py", "", 5, None]})
        cfg = roles.read_config(p); self.assertEqual([s["name"] for s in cfg["steps"]], ["ok"]); self.assertEqual(cfg["protect"], ["a.py"])

    def test_missing_or_damaged_config_is_empty_not_a_crash(self):
        _, _, p = workspace(); cfg = roles.read_config(p); self.assertEqual((cfg["steps"], cfg["protect"]), ([], []))
        write(p.config, "[1, 2]"); self.assertEqual(roles.read_config(p)["steps"], [], "a config that is not an object is ignored")
        write(p.config, "nope"); self.assertEqual(roles.read_config(p)["steps"], [])

    def test_bless_requires_passing_tests_and_a_real_file(self):
        root, work, p = workspace(); write_config(p, work, protect=["app.py"]); cfg = roles.read_config(p)
        ok, note = roles.bless(p, cfg, "app.py"); self.assertFalse(ok); self.assertIn("no such file", note)
        write(os.path.join(work, "app.py"), "v1")
        ok, note = roles.bless(p, cfg, "app.py", tests="exit 1"); self.assertFalse(ok); self.assertIn("tests failed", note)
        self.assertFalse(os.path.exists(roles.good_copy(p, "app.py")), "a failed test must not bless anything")
        ok, note = roles.bless(p, cfg, "app.py", tests="exit 0"); self.assertTrue(ok); self.assertEqual(read(roles.good_copy(p, "app.py")), "v1")

    def test_differing_only_reports_blessed_and_changed_files(self):
        root, work, p = workspace(); write_config(p, work, protect=["a.py", "b.py", "c.py"]); cfg = roles.read_config(p)
        for n in "abc": write(os.path.join(work, n + ".py"), "1")
        self.assertEqual(roles.differing(p, cfg), [], "nothing is blessed yet, so nothing can differ")
        roles.bless(p, cfg, "a.py"); roles.bless(p, cfg, "b.py"); write(os.path.join(work, "a.py"), "2")
        self.assertEqual(roles.differing(p, cfg), ["a.py"], "only the changed, blessed file differs (c.py was never blessed)")

    def test_restore_is_deliberate_and_needs_a_good_copy(self):
        root, work, p = workspace(); write_config(p, work, protect=["a.py"]); cfg = roles.read_config(p); live = os.path.join(work, "a.py")
        write(live, "good"); ok, note = roles.restore(p, cfg, "a.py"); self.assertFalse(ok); self.assertIn("no good copy", note)
        roles.bless(p, cfg, "a.py"); write(live, "bad"); ok, _ = roles.restore(p, cfg, "a.py"); self.assertTrue(ok); self.assertEqual(read(live), "good")

    def test_good_copy_names_cannot_escape_the_good_folder(self):
        _, _, p = workspace()
        for rel in ("../../etc/passwd", "a/b/c.py", "..\\x"): self.assertEqual(os.path.dirname(roles.good_copy(p, rel)), p.good, rel)


class TestTickets(unittest.TestCase):
    def test_open_is_idempotent_and_close_records_history(self):
        _, _, p = workspace()
        self.assertTrue(roles.open_ticket(p, "k", "why")); self.assertFalse(roles.open_ticket(p, "k", "why again"), "the same ticket is not opened twice")
        self.assertEqual(len(roles.tickets(p)["open"]), 1)
        roles.close_ticket(p, "k", "fixed"); t = roles.tickets(p); self.assertEqual(t["open"], {}); self.assertEqual(t["closed"][0]["how"], "fixed")
        roles.close_ticket(p, "never-opened", "x"); self.assertEqual(len(roles.tickets(p)["closed"]), 1, "closing nothing records nothing")

    def test_history_is_capped_and_reasons_are_cut(self):
        _, _, p = workspace()
        for i in range(60): roles.open_ticket(p, "k%d" % i, "y" * 900); roles.close_ticket(p, "k%d" % i, "n" * 900)
        t = roles.tickets(p); self.assertEqual(len(t["closed"]), 40); self.assertLessEqual(len(t["closed"][0]["why"]), 300); self.assertLessEqual(len(t["closed"][0]["how"]), 200)

    def test_heal_never_touches_an_edit_ticket(self):
        _, _, p = workspace(); ok, note = roles.heal_one(p, "edit:app.py"); self.assertFalse(ok); self.assertIn("never overwritten", note)
        self.assertFalse(roles.heal_one(p, "something:unknown")[0])
        self.assertTrue(roles.heal_one(p, "step:gone")[0], "a step that no longer exists is simply resolved")


class TestNoteAndCli(unittest.TestCase):
    def test_resume_note_names_the_first_command_and_steps(self):
        root, work, p = workspace(); write_config(p, work, steps=[{"name": "s1", "cmd": "echo 1"}]); roles.write_note(p, roles.read_config(p))
        text = read(p.note); self.assertIn("FIRST COMMAND ON ANY RESUME", text); self.assertIn("s1: pending", text); self.assertIn("none", text)

    def test_init_writes_once_and_never_overwrites(self):
        root = tempfile.mkdtemp(); d = os.path.join(root, "sh")
        self.assertEqual(main(["init", "--dir", d]), 0); first = read(os.path.join(d, "selfheal.json"))
        self.assertEqual(main(["init", "--dir", d]), 1, "a second init refuses"); self.assertEqual(read(os.path.join(d, "selfheal.json")), first)

    def test_bless_and_restore_need_a_file_name(self):
        root = tempfile.mkdtemp(); self.assertEqual(main(["bless", "--dir", os.path.join(root, "sh")]), 2)

    def test_status_runs_on_an_empty_folder(self):
        root = tempfile.mkdtemp(); self.assertEqual(main(["status", "--dir", os.path.join(root, "sh")]), 0)


class TestRealProcesses(unittest.TestCase):
    """Real detached processes. Slow (about a minute) but this is the point of the tool."""
    def setUp(self):
        self.root, self.work, self.p = workspace(); self.addCleanup(kill_all, self.p)

    def test_a_flaky_step_is_retried_until_it_passes_with_no_human(self):
        flag = os.path.join(self.root, "flag")
        write_config(self.p, self.work, steps=[{"name": "flaky", "cmd": "bash -c 'if [ -f %s ]; then echo PASSED; else touch %s; echo no; exit 1; fi'" % (flag, flag), "must_contain": "PASSED", "timeout": 30},
                                              {"name": "next", "cmd": "echo ok", "must_contain": "ok", "after": "flaky", "timeout": 30}])
        main(["start", "--dir", self.p.dir])
        def done(): return core.load(self.p.state, {"steps": {}})["steps"].get("next", {}).get("status") == "done"
        self.assertTrue(wait_for(done, 150), "the step never passed on its own: " + read(self.p.log)[-600:])
        st = core.load(self.p.state, {"steps": {}})["steps"]; self.assertEqual(st["flaky"]["tries"], 2, "it failed once, then passed on the retry")
        log = read(self.p.log); self.assertIn("TICKET opened step:flaky", log); self.assertIn("DONE flaky", log)

    def test_every_role_comes_back_when_killed(self):
        write_config(self.p, self.work, steps=[]); main(["start", "--dir", self.p.dir])
        self.assertTrue(wait_for(lambda: all(core.alive(r, self.p) for r in core.ROLES), 20), "the three roles did not start")
        for role in ("worker", "healer", "observer"):
            for pid in core.find_pids(role, self.p.dir): os.kill(pid, signal.SIGKILL)
            time.sleep(1)
            self.assertTrue(wait_for(lambda: core.alive(role, self.p), 100), "%s was not brought back" % role)
        self.assertTrue(wait_for(lambda: all(core.alive(r, self.p) and (r == "worker" or core.age(self.p, r) < 30) for r in core.ROLES), 60), "not all three healthy after the kills")

    def test_start_never_makes_a_second_copy(self):
        write_config(self.p, self.work); main(["start", "--dir", self.p.dir]); wait_for(lambda: all(core.alive(r, self.p) for r in core.ROLES), 20)
        before = {r: core.find_pids(r, self.p.dir) for r in core.ROLES}; main(["start", "--dir", self.p.dir]); main(["start", "--dir", self.p.dir])
        self.assertEqual({r: core.find_pids(r, self.p.dir) for r in core.ROLES}, before, "repeating start must not add processes")
        for r in core.ROLES: self.assertEqual(len(before[r]), 1)

    def test_a_protected_file_you_edit_is_never_reverted(self):
        live = os.path.join(self.work, "app.py"); write(live, "v1"); write_config(self.p, self.work, protect=["app.py"]); cfg = roles.read_config(self.p)
        roles.bless(self.p, cfg, "app.py"); write(live, "v2 my edit"); main(["start", "--dir", self.p.dir])
        self.assertTrue(wait_for(lambda: "edit:app.py" in roles.tickets(self.p)["open"], 60), "no edit ticket was raised")
        time.sleep(45); self.assertEqual(read(live), "v2 my edit", "THE HEALER OVERWROTE AN EDIT")
        self.assertEqual(roles.tickets(self.p)["open"]["edit:app.py"]["heals"], 0, "the healer must not even attempt it")

    def test_a_step_that_always_fails_is_retried_with_backoff_and_never_crashes_anything(self):
        write_config(self.p, self.work, steps=[{"name": "bad", "cmd": "exit 1", "timeout": 10}]); main(["start", "--dir", self.p.dir])
        self.assertTrue(wait_for(lambda: core.load(self.p.state, {"steps": {}})["steps"].get("bad", {}).get("status") in ("needs_fix", "pending", "running"), 30))
        time.sleep(20); self.assertTrue(all(core.alive(r, self.p) for r in core.ROLES), "a failing step must never take a role down")
        self.assertIn("FAILED bad", read(self.p.log))


if __name__ == "__main__": unittest.main(verbosity=2)
