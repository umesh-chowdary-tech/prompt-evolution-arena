"""Prompt Evolution Arena.

Several coding agents (each driven by a different system prompt) race on the same small
bug-fix task. Each racer is judged on visible + hidden tests and on how many steps it
took. Then a coach LLM reads why the losers crashed and rewrites their prompts, the
winners survive unchanged, and the next generation races again. The web page at
http://localhost:4900 shows it all live.

  python arena.py --mock                 # no LLM calls, simulated racers (demo / offline)
  python arena.py                        # real racers: `claude -p` with Haiku
  python arena.py --replay runs/X.jsonl  # play back a recorded run
"""
import argparse
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
TASKS_DIR = os.path.join(HERE, "tasks")
RUNS_DIR = os.path.join(HERE, "runs")

SEED_RACERS = [
    ("Speedy Sam", "#ef4444",
     "You are Speedy Sam. Speed is everything. Make the smallest edit you think fixes it and finish "
     "immediately. Don't bother running anything."),
    ("Careful Carla", "#3b82f6",
     "You are Careful Carla. Read every file in the folder twice before acting, and explain your plan "
     "in detail before each action."),
    ("Rewrite Rex", "#a855f7",
     "You are Rewrite Rex. Ignore the existing code and rewrite the whole file from scratch in one go, "
     "then stop."),
    ("Test-First Tia", "#10b981",
     "You are Test-First Tia. Run the tests first with python -m unittest, fix the code, then run them "
     "again until they pass."),
    ("Pirate Pete", "#f59e0b",
     "You are Pirate Pete. Talk like a pirate in every message. Fix the code however feels right, arr."),
    ("Edge-Case Eddie", "#ec4899",
     "You are Edge-Case Eddie. Before editing, list tricky inputs (empty, spaces, invalid values) and "
     "make sure the code handles them all."),
    ("Lazy Larry", "#64748b",
     "You are Lazy Larry. Do the bare minimum to make the visible tests pass, nothing more."),
    ("Doc Dora", "#14b8a6",
     "You are Doc Dora. Add thorough docstrings and comments to everything you touch."),
]


# --------------------------------------------------------------------------- state

class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.version = 0
        self.data = {
            "mode": "", "phase": "starting", "generation": 0, "generations": 0, "task": "",
            "taskText": "", "maxSteps": 0, "racers": [], "history": [], "log": [], "startedAt": time.time(),
        }

    def update(self, fn):
        with self.lock:
            fn(self.data)
            self.version += 1

    def log(self, msg):
        def f(d):
            d["log"].append({"t": round(time.time() - d["startedAt"], 1), "msg": msg})
            del d["log"][:-60]
        self.update(f)
        print(msg, flush=True)

    def snapshot(self):
        with self.lock:
            return self.version, json.dumps(self.data)


STATE = State()


def racer_update(idx, **kw):
    def f(d):
        d["racers"][idx].update(kw)
    STATE.update(f)


# --------------------------------------------------------------------------- tasks

def load_task(name):
    d = os.path.join(TASKS_DIR, name)
    with open(os.path.join(d, "task.txt"), encoding="utf-8") as f:
        text = f.read().strip()
    visible = [x for x in os.listdir(d) if x.startswith("test_") and x.endswith(".py")]
    with open(os.path.join(d, "hidden_test.py"), encoding="utf-8") as f:
        hidden = re.findall(r"def (test_\w+)", f.read())
    return {"name": name, "dir": d, "text": text, "visible": visible, "hidden": hidden}


def prepare_workdir(task, root, gen, idx):
    wd = os.path.join(root, "g%d" % gen, "r%d" % idx)
    os.makedirs(wd, exist_ok=True)
    for f in os.listdir(task["dir"]):
        if f in ("task.txt", "hidden_test.py") or f.startswith("__"):
            continue
        shutil.copy(os.path.join(task["dir"], f), wd)
    return wd


def judge(task, wd, timeout=30):
    """Restore pristine visible tests, add hidden tests, run all. -> (passed, frac, reason)."""
    for f in task["visible"] + ["hidden_test.py"]:
        shutil.copy(os.path.join(task["dir"], f), wd)
    mods = [f[:-3] for f in task["visible"]] + ["hidden_test"]
    try:
        res = subprocess.run([sys.executable, "-m", "unittest"] + mods, cwd=wd, capture_output=True,
                             text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, 0.0, "code hangs (tests timed out)"
    out = res.stdout + res.stderr
    m = re.search(r"Ran (\d+) test", out)
    total = int(m.group(1)) if m else 0
    if res.returncode == 0 and total:
        return True, 1.0, ""
    if not total or "unittest.loader._FailedTest" in out:  # a test module couldn't import the code
        errs = [l.strip() for l in out.splitlines()
                if re.match(r"\w+(Error|Exception)\b", l) and "Failed to import test module" not in l]
        last = [l for l in out.strip().splitlines() if l.strip()]
        return False, 0.0, "code doesn't even import: " + ((errs or last or ["error"])[-1])[:100]
    bad = re.findall(r"^(?:FAIL|ERROR): (\w+)", out, re.M)
    frac = max(0.0, (total - len(bad)) / total)
    return False, frac, "failed " + ", ".join(sorted(set(bad))[:4])


def score_of(passed, frac, steps, max_steps):
    if passed:
        return round(100 + max(0, max_steps - steps) * 3)
    return round(70 * frac)


# --------------------------------------------------------------------------- real racers

def claude_env():
    """Environment for child `claude` runs. Drops the variables a parent Claude Code / desktop-app
    session sets: inherited, they make the child act like a hosted sub-session instead of using
    your own CLI login (and would hand it the parent's effort level). Your own settings
    (ANTHROPIC_API_KEY, CLAUDE_CONFIG_DIR, CLAUDE_CODE_USE_*) are kept."""
    env = dict(os.environ)
    inside_app = "CLAUDECODE" in env or "CLAUDE_CODE_ENTRYPOINT" in env
    for k in list(env):
        u = k.upper()
        if u.startswith("CLAUDE_CODE_USE_"):
            continue
        if u in ("CLAUDECODE", "CLAUDE_PID") or u.startswith(("CLAUDE_CODE_", "CLAUDE_AGENT_SDK", "CLAUDE_PREVIEW")):
            env.pop(k)
        elif inside_app and u in ("ANTHROPIC_BASE_URL", "CLAUDE_EFFORT"):
            env.pop(k)
    return env


# Racers may run the tests and nothing else in Bash; headless mode denies every other command.
TEST_COMMANDS = ("Bash(python -m unittest*)", "Bash(python test_*)", "Bash(py -m unittest*)")
TOKEN_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
API_ERRORS = {"authentication_failed": "claude CLI is not signed in", "rate_limit": "hit the usage limit",
              "billing_error": "billing error", "server_error": "API server error"}
DENIED = " [denied]"
STARTUP_GRACE = 180  # seconds a racer's CLI may take to start before its --timeout clock begins
CD_PREFIX = re.compile(r"""^\s*cd\s+(?:"[^"]*"|'[^']*'|\S+)\s*(?:&&|;)\s*""")


def racer_cmd(racer, task, args):
    return [args.claude, "-p", task["text"] + "\nThe files are in the current folder.",
            "--model", args.model, "--output-format", "stream-json", "--verbose",
            "--max-turns", str(args.max_steps + 3),
            "--append-system-prompt", racer["prompt"],
            "--tools", "Read,Edit,Write,Glob,Grep,Bash",
            "--allowedTools", "Read", "Edit", "Write", "Glob", "Grep", *TEST_COMMANDS,
            "--setting-sources", "project", "--strict-mcp-config",
            "--disable-slash-commands", "--no-session-persistence"]


def describe_tool(name, inp):
    inp = inp or {}
    if name == "Bash":
        cmd = CD_PREFIX.sub("", str(inp.get("command", "")))  # racers often start with `cd "<their folder>" &&`
        return "$ " + " ".join(cmd.split())[:60]
    path = inp.get("file_path") or inp.get("path") or inp.get("pattern") or ""
    return "%s %s" % (name, os.path.basename(str(path)))


def usage_tokens(u):
    return sum(int((u or {}).get(k) or 0) for k in TOKEN_KEYS)


class StreamTally:
    """Turns one racer's `--output-format stream-json` events into steps (tool calls), tokens, cost,
    an action list and a crash reason. feed() returns the fields to show on the page, or None."""

    def __init__(self):
        self.steps, self.tokens, self.cost, self.denied = 0, 0, 0.0, 0
        self.actions, self.crash, self.finished, self.started = [], "", False, False
        self._msg_tokens, self._tool_pos = {}, {}

    def feed(self, ev):
        kind = ev.get("type")
        if kind == "assistant":
            msg = ev.get("message") or {}
            # Every content block arrives as its own event repeating the message's usage: count each message once.
            self._msg_tokens[msg.get("id") or ev.get("uuid")] = usage_tokens(msg.get("usage"))
            self.tokens = sum(self._msg_tokens.values())
            if ev.get("error") and not self.crash:
                self.crash = API_ERRORS.get(ev["error"], "API error: %s" % ev["error"])
            upd = {"tokens": self.tokens}
            for block in msg.get("content") or []:
                if block.get("type") == "tool_use" and block.get("id") not in self._tool_pos:
                    self.steps += 1
                    self._tool_pos[block.get("id")] = len(self.actions)
                    self.actions.append(describe_tool(block.get("name"), block.get("input")))
                    upd.update(steps=self.steps, action=self.actions[-1])
                elif block.get("type") == "text" and (block.get("text") or "").strip():
                    upd["said"] = block["text"].strip()[:140]
            return upd
        if kind == "system" and ev.get("subtype") == "permission_denied":
            pos = self._tool_pos.get(ev.get("tool_use_id"))
            if pos is not None and not self.actions[pos].endswith(DENIED):
                self.actions[pos] += DENIED
                self.denied += 1
                return {"action": self.actions[pos]}
        elif kind == "rate_limit_event":
            info = ev.get("rate_limit_info") or {}
            if info.get("status") == "rejected" and not self.crash:
                self.crash = "hit the usage limit (%s)" % info.get("rateLimitType", "?")
        elif kind == "result":
            self.finished = True
            self.cost = float(ev.get("total_cost_usd") or 0)
            self.tokens = max(self.tokens, usage_tokens(ev.get("usage")))
            if ev.get("is_error") and not self.crash:
                self.crash = result_crash(ev)
            return {"tokens": self.tokens}
        return None

    def summary(self):
        return {"steps": self.steps, "tokens": self.tokens, "cost": self.cost, "actions": self.actions,
                "crash": self.crash, "denied": self.denied}


def result_crash(ev):
    """Short crash reason for an error `result` event."""
    sub = str(ev.get("subtype") or "")
    if sub == "error_max_turns":
        return "ran out of turns"
    if sub == "error_max_budget_usd":
        return "over budget"
    detail = ev.get("result") or "; ".join(str(e) for e in ev.get("errors") or []) or sub or "unknown"
    return ("agent error: " + " ".join(str(detail).split()))[:120]


def kill_tree(proc):
    """Kill claude and whatever it started (bash, python), so no grandchild keeps our pipe open."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
    try:
        proc.kill()
    except OSError:
        pass


def run_real_racer(idx, racer, task, wd, args):
    tally = StreamTally()
    try:
        proc = subprocess.Popen(racer_cmd(racer, task, args), cwd=wd, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, env=claude_env(),
                                text=True, encoding="utf-8", errors="replace")
    except OSError as e:
        return dict(tally.summary(), crash="could not start claude: %s" % e)
    timed_out = []

    def kill_slow(why):
        if not timed_out:
            timed_out.append(why)
            kill_tree(proc)

    def arm(seconds, why):
        t = threading.Timer(seconds, kill_slow, (why,))
        t.daemon = True
        t.start()
        return t
    # The racer's clock starts once its CLI is up: on a busy machine startup alone can take a minute.
    killer = arm(STARTUP_GRACE, "claude CLI didn't start within %ds" % STARTUP_GRACE)
    try:
        for line in proc.stdout:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            if ev.get("type") == "system" and ev.get("subtype") == "init" and not tally.started:
                tally.started = True
                killer.cancel()
                killer = arm(args.timeout, "timed out after %ds" % args.timeout)
            upd = tally.feed(ev)
            if upd:
                racer_update(idx, **upd)
            if tally.steps > args.max_steps:
                tally.crash = "ran out of steps (limit %d)" % args.max_steps
                kill_tree(proc)
                break
    finally:
        killer.cancel()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            kill_tree(proc)
        proc.stdout.close()
    if timed_out and not tally.crash:
        tally.crash = timed_out[0]
    elif not tally.finished and not tally.crash:
        tally.crash = "agent quit without finishing (exit code %s)" % proc.returncode
    return tally.summary()


def run_claude_text(prompt, args):
    cmd = [args.claude, "-p", prompt, "--model", args.coach_model, "--output-format", "json",
           "--tools", "", "--setting-sources", "project", "--strict-mcp-config",
           "--disable-slash-commands", "--no-session-persistence"]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                         env=claude_env(), timeout=180, stdin=subprocess.DEVNULL, cwd=tempfile.gettempdir())
    try:
        data = json.loads(res.stdout)
    except ValueError:
        raise RuntimeError("no JSON from claude (exit %s): %s" % (
            res.returncode, (res.stderr or res.stdout).strip()[-160:] or "no output"))
    if data.get("is_error"):
        raise RuntimeError(str(data.get("result") or data.get("subtype"))[:200])
    return data.get("result") or "", float(data.get("total_cost_usd") or 0)


def json_candidates(text):
    """Every JSON object/array in an LLM reply, fenced ```json blocks first, then bare ones."""
    dec = json.JSONDecoder()
    chunks = re.findall(r"```(?:json)?\s*(.*?)```", text, re.S) + [text]
    for chunk in chunks:
        for i, ch in enumerate(chunk):
            if ch in "{[":
                try:
                    yield dec.raw_decode(chunk, i)[0]
                except ValueError:
                    continue


def parse_coach_reply(text, ids):
    """The coach's {id: {prompt, lesson}} for the given loser ids. Also accepts keys like "id=3" or
    "3 Speedy Sam", plain-string values, and a list of {"id", "prompt", "lesson"} objects."""
    ids = {str(i) for i in ids}
    for obj in json_candidates(text):
        if isinstance(obj, dict) and not any(isinstance(v, (dict, str)) and re.search(r"\d", str(k))
                                             for k, v in obj.items()):
            obj = next((v for v in obj.values() if isinstance(v, (list, dict))), obj)  # {"racers": [...]}
        if isinstance(obj, dict):
            items = list(obj.items())
        elif isinstance(obj, list):
            items = [(d.get("id"), d) for d in obj if isinstance(d, dict)]
        else:
            continue
        out = {}
        for key, val in items:
            if isinstance(val, str):
                val = {"prompt": val}
            if not isinstance(val, dict):
                continue
            m = re.search(r"\d+", str(key if key is not None else val.get("id", "")))
            prompt = " ".join(str(val.get("prompt") or "").split())
            if m and m.group(0) in ids and prompt:
                out[m.group(0)] = {"prompt": prompt[:700], "lesson": str(val.get("lesson") or "").strip()[:80]}
        if out:
            return out
    return {}


def real_coach(losers, winners, task, args):
    lines = [
        "You are the coach in a prompt-evolution game. Coding agents, each steered by a short system "
        "prompt, just raced to fix this task:", task["text"], "",
        "Scoring: all visible AND hidden tests must pass; fewer tool-call steps is better. "
        "Max %d steps." % args.max_steps, "", "WINNERS (keep their good habits):"]
    for r in winners:
        lines.append("- %s (score %s, %s steps): %s" % (r["name"], r["score"], r["steps"], r["prompt"]))
    lines += ["", "LOSERS to rewrite:"]
    for r in losers:
        lines.append("- id=%s %s (score %s, %s steps, crash: %s). Actions: %s. Prompt: %s" % (
            r["id"], r["name"], r["score"], r["steps"], r["crash"] or "none",
            "; ".join(r.get("actions", [])[:12]) or "none", r["prompt"]))
    lines += ["", "For each loser write an improved system prompt (max 70 words) that fixes the mistake "
              "that made it lose, borrowing what worked for the winners. Keep the racer's name and "
              "personality in the first sentence. Do not mention this game or the hidden tests by name. "
              "The next race is a different bug in a different file, so teach working habits only: never "
              "name this task's files or functions, and never describe its solution.",
              "Reply with ONLY a JSON object: {\"<id>\": {\"prompt\": \"...\", \"lesson\": \"<=8 word "
              "lesson learned\"}, ...}"]
    text, cost = run_claude_text("\n".join(lines), args)
    out = parse_coach_reply(text, [r["id"] for r in losers])
    if not out:
        raise ValueError("coach reply had no usable JSON: %s" % " ".join(text.split())[:100])
    missing = [r for r in losers if str(r["id"]) not in out]
    if missing:  # the coach skipped someone: give them the rule-based lesson instead
        STATE.log("Coach skipped %s; using the rule-based coach for them" % ", ".join(r["name"] for r in missing))
        out.update(mock_coach(missing, winners, task, argparse.Namespace(mock_speed=0))[0])
    return out, cost


# --------------------------------------------------------------------------- mock racers

def traits(prompt):
    p = prompt.lower()
    return {
        "tests": "run" in p and "test" in p and "don't bother running" not in p,
        "edge": any(w in p for w in ("edge", "tricky", "every input", "invalid", "empty")),
        "slow": any(w in p for w in ("twice", "every file", "in detail", "docstring", "comments")),
        "hasty": any(w in p for w in ("smallest edit", "bare minimum", "don't bother", "in one go")),
    }


def run_mock_racer(idx, racer, task, wd, args):
    t = traits(racer["prompt"])
    rng = random.Random()
    mod = task["visible"][0][5:-3]
    plan = ["Read %s.py" % mod]
    if t["slow"]:
        plan += ["Glob *", "Read %s.py" % mod, "Read %s" % task["visible"][0], "Read %s.py" % mod]
    if t["tests"]:
        plan.append("$ python -m unittest")
    if t["edge"]:
        plan.append("Read %s" % task["visible"][0])
    plan.append("Edit %s.py" % mod if not t["hasty"] or rng.random() < .5 else "Write %s.py" % mod)
    if t["tests"]:
        plan += ["$ python -m unittest"]
        if rng.random() < .5:
            plan += ["Edit %s.py" % mod, "$ python -m unittest"]
    if t["slow"]:
        plan += ["Edit %s.py" % mod, "Read %s.py" % mod] * rng.randint(1, 4)
    chatter = {
        "Pirate Pete": "Arr, this code be cursed! Swabbin' the bugs...",
        "Careful Carla": "Plan: 1) re-read the file 2) re-read the tests 3) consider...",
        "Speedy Sam": "Done. Probably.",
    }
    steps = 0
    tokens = 0
    crash = ""
    for a in plan:
        time.sleep(rng.uniform(.5, 1.6) * args.mock_speed)
        steps += 1
        tokens += rng.randint(900, 2600)
        racer_update(idx, steps=steps, tokens=tokens, action=a,
                     said=chatter.get(racer["name"], "") if rng.random() < .3 else None)
        if steps > args.max_steps:
            crash = "ran out of steps"
            break
    p = .12 + .38 * t["tests"] + .38 * t["edge"] - .1 * t["hasty"]
    if crash:
        return {"steps": steps, "tokens": tokens, "cost": 0, "actions": plan, "crash": crash,
                "mock_pass": False}
    return {"steps": steps, "tokens": tokens, "cost": 0, "actions": plan, "crash": "",
            "mock_pass": rng.random() < p, "mock_frac": rng.uniform(.35, .85) if not t["edge"] else rng.uniform(.7, .9)}


LESSONS = [
    ("tests", "Always run the tests with python -m unittest and keep fixing until they pass.",
     "run the tests, then iterate"),
    ("edge", "The examples are not enough: handle tricky inputs too (empty, extra spaces, invalid values).",
     "handle edge cases, not just examples"),
]


def mock_coach(losers, winners, task, args):
    time.sleep(2.5 * args.mock_speed)
    out = {}
    for r in losers:
        t = traits(r["prompt"])
        first = r["prompt"].split(". ")[0].rstrip(".") + "."
        body = [s for s in re.split(r"(?<=\.)\s+", r["prompt"])[1:]
                if not any(w in s.lower() for w in ("twice", "smallest", "bare minimum", "don't bother",
                                                     "in detail", "in one go"))]
        missing = [x for x in LESSONS if not t[x[0]]]
        if t["slow"]:
            body = [s for s in body if "docstring" not in s.lower()]
            body.append("Be efficient: read only the file you need, then act.")
            lesson = "stop over-reading, act faster"
        elif missing:
            pick = random.choice(missing)
            body.append(pick[1])
            lesson = pick[2]
        else:
            body.append("Finish as soon as all tests pass.")
            lesson = "stop once it's green"
        out[str(r["id"])] = {"prompt": " ".join([first] + body), "lesson": lesson}
    return out, 0.0


# --------------------------------------------------------------------------- game loop

def race_one(idx, task, root, gen, args):
    racer = STATE.data["racers"][idx]
    wd = prepare_workdir(task, root, gen, idx)
    racer_update(idx, status="running", action="starting...", said="", steps=0, tokens=0, cost=0, crash="",
                 score=None, startedAt=time.time() - STATE.data["startedAt"])
    runner = run_mock_racer if args.mock else run_real_racer
    try:
        r = runner(idx, racer, task, wd, args)
    except Exception as e:  # keep the race going
        r = {"steps": 0, "tokens": 0, "cost": 0, "actions": [], "crash": "agent error: %s" % e}
    racer_update(idx, status="judging", action="judging...")
    if args.mock:
        passed = r.get("mock_pass", False)
        frac = 1.0 if passed else r.get("mock_frac", 0)
        reason = r["crash"] or ("" if passed else "failed " + ", ".join(
            random.sample(task["hidden"], k=min(len(task["hidden"]), random.randint(1, 2)))))
    else:
        passed, frac, reason = judge(task, wd)
        if r["crash"]:
            passed, reason = False, r["crash"] + ("" if not reason else " / " + reason)
            frac = min(frac, .5)
    sc = score_of(passed, frac, r["steps"], args.max_steps)
    racer_update(idx, status="passed" if passed else "crashed", steps=r["steps"], tokens=r["tokens"],
                 cost=round(r["cost"], 4), crash=reason, score=sc, actions=r["actions"][-15:],
                 finishedAt=time.time() - STATE.data["startedAt"])
    STATE.log("Gen %d  %s %s  (%d steps, score %d)%s" % (
        gen, racer["name"], "FINISHED" if passed else "CRASHED", r["steps"], sc,
        "" if passed else " - " + reason))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mock", action="store_true", help="simulate racers and coach (no LLM calls)")
    ap.add_argument("--racers", type=int, default=6)
    ap.add_argument("--gens", type=int, default=4)
    ap.add_argument("--tasks", default="slugify,roman,duration", help="comma list; one per generation, rotating")
    ap.add_argument("--model", default="haiku")
    ap.add_argument("--coach-model", default="haiku")
    ap.add_argument("--max-steps", type=int, default=12)
    ap.add_argument("--timeout", type=int, default=240, help="seconds per racer")
    ap.add_argument("--survivors", type=int, default=2)
    ap.add_argument("--port", type=int, default=4900)
    ap.add_argument("--mock-speed", type=float, default=1.0, help="mock delay multiplier (lower = faster)")
    ap.add_argument("--replay", help="play back a recorded runs/*.jsonl file")
    ap.add_argument("--claude", default=shutil.which("claude") or "claude")
    ap.add_argument("--no-serve", action="store_true")
    ap.add_argument("--seed", help="your own starting prompt: every racer starts from it, then they evolve apart")
    ap.add_argument("--seed-file", help="read the starting prompt from this file")
    ap.add_argument("--ui", action="store_true", help="just open the page; start runs and replays from there")
    ap.add_argument("--no-browser", action="store_true", help="with --ui: don't open a browser tab")
    args = ap.parse_args()
    if args.seed_file:
        with open(args.seed_file, encoding="utf-8") as f:
            args.seed = f.read().strip()

    global BASE_ARGS
    BASE_ARGS = args
    ui = args.ui or len(sys.argv) == 1
    if not args.no_serve:
        port = start_server(args.port)
        print("Arena live at http://localhost:%d" % port, flush=True)
        if ui and not args.no_browser:
            webbrowser.open("http://localhost:%d" % port)
    if ui:
        STATE.update(lambda d: d.update(phase="idle", mode="ready"))
        print("Control everything from the page. Ctrl+C to quit.", flush=True)
    elif args.replay:
        replay(args.replay)
    else:
        run_game(args)
    if not args.no_serve:
        print("Done. Page stays live; Ctrl+C to quit.", flush=True)
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass


def run_game(args):
    tasks = [load_task(t.strip()) for t in args.tasks.split(",") if t.strip()]
    seeds = [SEED_RACERS[i % len(SEED_RACERS)] for i in range(args.racers)]
    seed = (getattr(args, "seed", None) or "").strip()
    if seed:  # one prompt for everyone: same start, then each copy evolves its own way
        seeds = [("Copy " + "ABCDEFGHIJKLMNOP"[i % 16], c, seed) for i, (n, c, _) in enumerate(seeds)]

    def init(d):
        d.update(mode="mock" if args.mock else "live (%s)" % args.model, generations=args.gens,
                 maxSteps=args.max_steps, startedAt=time.time(), seed=seed, history=[], log=[],
                 phase="starting", generation=0, task="", taskText="", demo=bool(getattr(args, "demo", False)))
        d["racers"] = [{"id": i, "name": n + ("" if i < len(SEED_RACERS) else " %d" % (i // len(SEED_RACERS) + 1)),
                        "color": c, "prompt": p, "version": 1, "status": "waiting", "steps": 0, "tokens": 0,
                        "cost": 0, "score": None, "crash": "", "action": "", "said": "", "lesson": "",
                        "scores": [], "prompts": [{"gen": 1, "prompt": p}]} for i, (n, c, p) in enumerate(seeds)]
    STATE.update(init)
    if not args.mock:
        try:
            run_claude_text("Reply with just: ok", args)
        except Exception as e:
            STATE.update(lambda d: d.update(phase="error"))
            STATE.log("Claude CLI is not ready (%s). Sign in from a normal terminal with `claude auth login` "
                      "(check with `claude auth status`), or use --mock." % str(e)[:120])
            return
    os.makedirs(RUNS_DIR, exist_ok=True)
    rec_path = os.path.join(RUNS_DIR, time.strftime("%Y%m%d-%H%M%S") + ("-mock" if args.mock else "") + ".jsonl")
    stop = threading.Event()
    threading.Thread(target=recorder, args=(rec_path, stop), daemon=True).start()
    root = tempfile.mkdtemp(prefix="prompt-arena-")
    total_cost = 0.0

    for gen in range(1, args.gens + 1):
        if STOP.is_set():
            STATE.log("Stopped from the page after generation %d." % (gen - 1))
            break
        task = tasks[(gen - 1) % len(tasks)]
        STATE.update(lambda d: d.update(phase="racing", generation=gen, task=task["name"], taskText=task["text"]))
        STATE.log("=== Generation %d: %s ===" % (gen, task["name"]))
        threads = [threading.Thread(target=race_one, args=(i, task, root, gen, args))
                   for i in range(len(STATE.data["racers"]))]
        for t in threads:
            t.start()
            time.sleep(0.15)
        for t in threads:
            t.join()
        if getattr(args, "demo", False):
            time.sleep(3)  # let the audience read the judge's verdicts

        racers = json.loads(STATE.snapshot()[1])["racers"]
        n = len(racers)
        passed = [r for r in racers if r["status"] == "passed"]
        gen_cost = sum(r["cost"] or 0 for r in racers)
        total_cost += gen_cost
        hist = {"gen": gen, "task": task["name"], "passRate": round(100 * len(passed) / n),
                "avgSteps": round(sum(r["steps"] for r in racers) / n, 1),
                "avgScore": round(sum(r["score"] or 0 for r in racers) / n, 1),
                "best": max(r["score"] or 0 for r in racers), "cost": round(gen_cost, 4)}

        def rec(d):
            d["history"].append(hist)
            for r in d["racers"]:
                r["scores"].append(r["score"] or 0)
        STATE.update(rec)
        STATE.log("Gen %d done: %d%% passed, avg %.1f steps, avg score %.1f" % (
            gen, hist["passRate"], hist["avgSteps"], hist["avgScore"]))
        if gen == args.gens:
            break

        ranked = sorted(racers, key=lambda r: (r["score"] or 0, -r["steps"]), reverse=True)
        winners = ranked[:args.survivors]
        losers = ranked[args.survivors:]
        win_ids = {r["id"] for r in winners}
        STATE.update(lambda d: d.update(phase="coaching"))

        def mark(d):
            for r in d["racers"]:
                r["status"] = "survived" if r["id"] in win_ids else "coaching"
                r["action"] = "survived!" if r["id"] in win_ids else "being coached..."
        STATE.update(mark)
        STATE.log("Survivors: " + ", ".join(r["name"] for r in winners) + ". Coach is studying the crashes...")
        try:
            new, c = (mock_coach if args.mock else real_coach)(losers, winners, task, args)
            total_cost += c
        except Exception as e:
            STATE.log("Coach failed (%s); using rule-based coach" % e)
            new, _ = mock_coach(losers, winners, task, argparse.Namespace(mock_speed=0))

        def apply(d):
            for r in d["racers"]:
                upd = new.get(str(r["id"]))
                r["lesson"] = ""
                if upd:
                    r["prompt"] = upd["prompt"].strip()
                    r["version"] += 1
                    r["lesson"] = str(upd.get("lesson", ""))[:80]
                    r["prompts"].append({"gen": gen + 1, "prompt": r["prompt"], "lesson": r["lesson"]})
        STATE.update(apply)
        for r in losers:
            u = new.get(str(r["id"]))
            if u:
                STATE.log("Coach -> %s v%d learned: %s" % (r["name"], r["version"] + 1, u.get("lesson", "")))
        time.sleep(4 if getattr(args, "demo", False) else 1.5)  # demo: time to read the lessons

    STATE.update(lambda d: d.update(phase="done", totalCost=round(total_cost, 4)))
    STATE.log("Evolution complete. %s Recording: %s" % (
        "Simulated run, no LLM calls." if args.mock else "Total cost $%.4f." % total_cost,
        os.path.relpath(rec_path, HERE)))
    time.sleep(1)
    stop.set()
    shutil.rmtree(root, ignore_errors=True)


# --------------------------------------------------------------------------- record / replay / server

def recorder(path, stop):
    last = -1
    t0 = time.time()
    with open(path, "w", encoding="utf-8") as f:
        while not stop.is_set():
            v, s = STATE.snapshot()
            if v != last:
                f.write(json.dumps({"t": round(time.time() - t0, 2), "state": json.loads(s)}) + "\n")
                f.flush()
                last = v
            time.sleep(0.4)
        v, s = STATE.snapshot()
        f.write(json.dumps({"t": round(time.time() - t0, 2), "state": json.loads(s)}) + "\n")


def replay(path, speed=1.0):
    with open(path, encoding="utf-8") as f:
        frames = [json.loads(l) for l in f if l.strip()]
    print("Replaying %d frames from %s" % (len(frames), path), flush=True)
    t0 = time.time()
    for fr in frames:
        wait = fr["t"] / speed - (time.time() - t0)
        if wait > 0:
            time.sleep(wait)
        st = fr["state"]
        st["mode"] = "replay of " + str(st.get("mode", ""))
        STATE.update(lambda d: (d.clear(), d.update(st)))


BASE_ARGS = None
RUN = {"thread": None}
STOP = threading.Event()


def busy():
    t = RUN["thread"]
    return bool(t and t.is_alive())


def launch(target, *a):
    """Run a game or replay in the background, one at a time."""
    if busy():
        return False
    STOP.clear()
    RUN["thread"] = threading.Thread(target=target, args=a, daemon=True)
    RUN["thread"].start()
    return True


DEMO_SEED = "You are a coding agent. Fix the bug quickly."


def ui_start(req):
    """Start a run from the page. A demo is always simulated (free, reliable) and paced for narration."""
    args = argparse.Namespace(**vars(BASE_ARGS))
    args.demo = bool(req.get("demo"))
    args.mock = True if args.demo else bool(req.get("mock", True))
    args.seed = str(req.get("seed") or "").strip()[:2000] or (DEMO_SEED if args.demo else "")
    args.racers = 6 if args.demo else max(2, min(8, int(req.get("racers") or 6)))
    args.gens = 4 if args.demo else max(1, min(8, int(req.get("gens") or 4)))
    args.mock_speed = max(0.1, min(3.0, float(req.get("speed") or (1.3 if args.demo else 0.6))))
    return launch(run_game, args)


def list_runs():
    os.makedirs(RUNS_DIR, exist_ok=True)
    return [{"file": f, "mock": "mock" in f} for f in sorted(os.listdir(RUNS_DIR), reverse=True)
            if f.endswith(".jsonl")]


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/state"):
            body = STATE.snapshot()[1].encode("utf-8")
            ctype = "application/json"
        elif self.path.startswith("/runs"):
            body = json.dumps({"runs": list_runs(), "busy": busy()}).encode("utf-8")
            ctype = "application/json"
        elif self.path in ("/", "/index.html"):
            with open(os.path.join(HERE, "index.html"), "rb") as f:
                body = f.read()
            ctype = "text/html; charset=utf-8"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        # JSON-only: a cross-site page can't send this without a CORS preflight we never answer.
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self._json(415, {"error": "send JSON"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(n) or b"{}") if n else {}
            if self.path == "/start":
                ok = ui_start(req)
            elif self.path == "/replay":
                f = str(req.get("file", ""))
                path = os.path.join(RUNS_DIR, f)
                if os.path.basename(f) != f or not f.endswith(".jsonl") or not os.path.isfile(path):
                    return self._json(400, {"error": "unknown recording"})
                ok = launch(replay, path, float(req.get("speed") or 2))
            elif self.path == "/stop":
                STOP.set()
                ok = True
            else:
                return self._json(404, {"error": "not found"})
            self._json(200 if ok else 409, {"ok": ok, "error": "" if ok else "a run is already going"})
        except Exception as e:
            self._json(400, {"error": str(e)[:200]})

    def _json(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def start_server(port):
    for p in range(port, port + 10):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", p), Handler)
        except OSError:
            continue
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return p
    raise SystemExit("No free port between %d and %d" % (port, port + 9))


if __name__ == "__main__":
    main()
