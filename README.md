# selfheal

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE) [![Python](https://img.shields.io/badge/python-3.8%2B-blue.svg)](https://www.python.org) [![Zero dependencies](https://img.shields.io/badge/dependencies-0-brightgreen.svg)](#) [![Built by WCN](https://img.shields.io/badge/built%20by-WCN%20Development%20Co-1f6feb.svg)](https://github.com/WCN-DEV-CO)

**Keep an AI agent's long job alive through cancelled tool calls, crashed processes and failed steps, without a human typing "keep going".**

Three small processes (a **worker**, an **observer** and a **healer**) run detached from your agent and watch each other. If a step fails, a ticket is opened and the step is retried until it really passes. If any one of the three dies, another one brings it back. Pure Python standard library, no dependencies.

```bash
git clone https://github.com/WCN-DEV-CO/selfheal && cd selfheal
python -m selfheal init            # writes .selfheal/selfheal.json
# edit .selfheal/selfheal.json: list your steps
python -m selfheal start           # launches worker, observer and healer, detached
python -m selfheal status
```

(Run from the repo folder, or `pip install .` to use it anywhere.)

## The problem this solves

If you run an AI coding agent on a long job, you have probably seen this:

1. The agent starts a long command or test run.
2. The platform **cancels the tool call** (a time limit, a dropped connection, a timeout).
3. The command dies with it, the agent loses its place, and the run **stops**.
4. You come back and type "keep going", again and again.

The root cause is that the *work lives and dies inside the tool call*. `selfheal` moves the work **out** of the tool call into detached processes that outlive it, and gives the agent one file to read to find its place again.

## How it works

| Process | Job | Watched by |
|---|---|---|
| **worker** | Runs your steps in order, retrying failures with backoff | observer |
| **observer** | Watches the work and the other two. Opens a **ticket** on any failure | healer |
| **healer** | Acts on tickets. Re-runs a failed step and **waits for the real result**. Relaunches a dead observer | observer |

- The observer relaunches a dead **worker** and heals a dead or silent **healer**.
- The healer relaunches a dead **observer**.
- A step that keeps failing is retried with backoff (30s, 1m, 2m, 5m, 10m). After 5 failed heals the ticket is **parked** so it never causes a restart storm, and the reason is written for a human.
- `RESUME.md` is rewritten continuously. Point your agent at it: *"after any cancelled or unknown tool call, read `.selfheal/RESUME.md`, fix the cause, continue."*

Everything lives in one folder (default `.selfheal/`): config, state, tickets, a log and heartbeats. Nothing touches the network and nothing reads secrets.

## Configuration

`.selfheal/selfheal.json`:

```json
{
  "cwd": ".",
  "worker_quiet_seconds": 1800,
  "protect": ["src/app.py"],
  "steps": [
    {"name": "tests",  "cmd": "pytest -q", "must_contain": "passed", "timeout": 900},
    {"name": "build",  "cmd": "make build", "after": "tests", "timeout": 1800}
  ]
}
```

| Field | Meaning |
|---|---|
| `steps[].cmd` | Any shell command |
| `steps[].must_contain` | Optional text the output must contain. Exit code alone is not proof |
| `steps[].after` | Run only once that step has passed |
| `steps[].timeout` | Seconds before the step is killed and counted as failed |
| `protect` | Files that have a blessed good copy (see the safety rule) |

## The safety rule (read this)

A healer that "fixes" a file by restoring it from a backup will **destroy your own edits**, because a file you are editing also differs from its backup. We learned this the hard way: an early version of this tool reverted a developer's work twice.

So `selfheal` **never restores a file just because it differs.** A differing protected file raises an `edit:` ticket that nothing auto-resolves. A file only becomes protected through an explicit step:

```bash
python -m selfheal bless src/app.py --tests "pytest tests/test_app.py"   # copies it ONLY if the tests pass
python -m selfheal restore src/app.py                                    # a deliberate, human decision
```

Keep a copy of unfinished work outside the folder before you edit a blessed file.

## Commands

```
init                   write a starter config (never overwrites)
start                  launch the three processes (safe to repeat: never starts a second copy)
status                 processes, steps, open tickets
stop                   stop observer and healer (the worker keeps running)
bless FILE [--tests C] make FILE the good copy, only if C passes
restore FILE           restore FILE from its good copy
worker|observer|healer run one role in the foreground
```

All commands take `--dir DIR` to choose the work folder, so you can run several independent systems.

## Using it with an AI agent

Put one line in your agent's instructions:

> At the start of a long task run `python -m selfheal start && python -m selfheal status`. After any cancelled, timed-out or unknown tool call, read `.selfheal/RESUME.md`, re-check real state, fix the root cause and continue. Never stop to ask me to restart you.

## What this does and does not do

**Does:** retry failed steps until they really pass; revive any of its own three processes within seconds to a minute; survive an agent tool call being cancelled; keep a resume note; refuse to overwrite your edits.

**Does not:**
- **Survive the whole machine or container restarting.** All three processes die together. Something outside (a scheduled job, a systemd unit, a cron entry) must run `python -m selfheal start` after a reboot. Running `start` is always safe to repeat.
- **Fix a step that fails for a real reason.** It retries with backoff, then parks the ticket and tells you why. It does not rewrite your code.
- Replace your agent. It keeps the *work* going; the agent still decides *what* the work is.

Developed on Linux. Windows uses detached process flags and macOS falls back to `ps` for process matching; both are best effort and less tested. Bug reports welcome.

## Related: retrying a single call

`selfheal` keeps a whole **run** alive. It retries a failed *step* on a fixed schedule (30 s, 1 min, 2 min, 5 min, 10 min) and does not add jitter, so a fleet of agents all retrying the same service would retry in step with each other.

For the single call inside a step, use its companion library [**retry-jitter**](https://github.com/WCN-DEV-CO/retry-jitter). Its `resilient()` decorator adds decorrelated jitter, a total time budget, a per-attempt timeout, `Retry-After` handling and a resumable state file, with zero dependencies. The two stack: `retry-jitter` keeps one call alive for seconds to minutes, `selfheal` keeps the whole job alive for hours.

## Tests

```bash
python -m unittest discover -s tests -v
```

The suite starts **real detached processes**, kills each one, and checks it comes back; checks a flaky step is retried to success with no human; checks a protected file you edited is never reverted; and checks the launcher leaks no file descriptors and leaves no zombie processes. It takes a few minutes.

## Why we are giving this away

We built this to keep our own long agent builds running, and it works. It is more useful to everyone hitting the same wall than it is valuable to us as a secret. MIT licensed. Use it, change it, ship it.

Built by [WCN Development Co](https://github.com/WCN-DEV-CO).
