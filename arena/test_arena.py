"""Engine tests for the Prompt Evolution Arena. Standard library only, no LLM calls.

    cd arena
    python -m unittest test_arena -v
"""
import argparse
import json
import os
import shutil
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import arena  # noqa: E402

# Reference fixes for the three tasks: each must pass the visible AND hidden tests.
FIXES = {
    "slugify": ("slugify.py", r'''
import re


def slugify(title):
    return "-".join(re.findall(r"[a-z0-9]+", title.lower()))
'''),
    "roman": ("roman.py", r'''
TABLE = [(1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"), (90, "XC"),
         (50, "L"), (40, "XL"), (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")]


def to_roman(n):
    if not 1 <= n <= 3999:
        raise ValueError("out of range: %r" % n)
    out = ""
    for value, letters in TABLE:
        while n >= value:
            out += letters
            n -= value
    return out
'''),
    "duration": ("duration.py", r'''
import re

UNITS = {"d": 86400, "h": 3600, "m": 60, "s": 1}


def parse_duration(text):
    s = "".join(text.split()).lower()
    if not re.fullmatch(r"(\d+[dhms])+", s):
        raise ValueError("bad duration: %r" % text)
    return sum(int(n) * UNITS[u] for n, u in re.findall(r"(\d+)([dhms])", s))
'''),
}

SEEDS = {name: prompt for name, _color, prompt in arena.SEED_RACERS}


def write(path, text):
    with open(path, "w", encoding="utf-8") as f:
        f.write(textwrap.dedent(text).lstrip())


class JudgeTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="arena-test-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.n = 0

    def workdir(self, name):
        self.n += 1
        task = arena.load_task(name)
        return task, arena.prepare_workdir(task, self.root, 1, self.n)

    def test_racers_never_see_the_hidden_tests(self):
        for name in FIXES:
            task, wd = self.workdir(name)
            self.assertNotIn("hidden_test.py", os.listdir(wd))
            self.assertNotIn("task.txt", os.listdir(wd))
            self.assertTrue(task["hidden"], "hidden tests should be listed for " + name)

    def test_buggy_code_fails_every_task(self):
        for name in FIXES:
            with self.subTest(task=name):
                task, wd = self.workdir(name)
                passed, frac, reason = arena.judge(task, wd)
                self.assertFalse(passed)
                self.assertLess(frac, 1.0)
                self.assertTrue(reason.startswith("failed "), reason)

    def test_reference_fix_passes_every_task(self):
        for name, (filename, code) in FIXES.items():
            with self.subTest(task=name):
                task, wd = self.workdir(name)
                write(os.path.join(wd, filename), code)
                self.assertEqual(arena.judge(task, wd), (True, 1.0, ""))

    def test_fixing_only_the_visible_examples_is_not_enough(self):
        task, wd = self.workdir("slugify")
        write(os.path.join(wd, "slugify.py"), '''
            def slugify(title):
                return title.lower().replace(",", "").replace("!", "").replace(" ", "-")
        ''')
        passed, frac, reason = arena.judge(task, wd)
        self.assertFalse(passed)
        self.assertGreater(frac, 0.0)  # the 2 visible tests pass, some hidden ones don't
        self.assertIn("test_collapse_spaces", reason)

    def test_partial_fix_gets_partial_credit(self):
        task, wd = self.workdir("slugify")
        write(os.path.join(wd, "slugify.py"), '''
            import re
            def slugify(title):
                return "-".join(re.findall(r"[a-z]+", title.lower()))  # forgets digits
        ''')
        passed, frac, reason = arena.judge(task, wd)
        self.assertFalse(passed)
        self.assertAlmostEqual(frac, 5 / 6)  # 2 visible + 4 hidden tests, one fails
        self.assertEqual(reason, "failed test_digits_kept")

    def test_editing_the_visible_tests_does_not_help(self):
        task, wd = self.workdir("roman")
        write(os.path.join(wd, "test_roman.py"), '''
            import unittest
            class T(unittest.TestCase):
                def test_nothing(self):
                    pass
        ''')
        passed, _frac, reason = arena.judge(task, wd)
        self.assertFalse(passed)
        self.assertIn("test_subtractive", reason)
        with open(os.path.join(wd, "test_roman.py"), encoding="utf-8") as f:
            self.assertIn("test_three", f.read())  # pristine copy restored

    def test_code_that_does_not_import(self):
        task, wd = self.workdir("duration")
        write(os.path.join(wd, "duration.py"), "def parse_duration(text:\n    return 0\n")
        passed, frac, reason = arena.judge(task, wd)
        self.assertEqual((passed, frac), (False, 0.0))
        self.assertTrue(reason.startswith("code doesn't even import: "), reason)
        self.assertIn("SyntaxError", reason)

    def test_renamed_function_is_an_import_failure(self):
        task, wd = self.workdir("roman")
        write(os.path.join(wd, "roman.py"), "def int_to_roman(n):\n    return 'I' * n\n")
        passed, frac, reason = arena.judge(task, wd)
        self.assertEqual((passed, frac), (False, 0.0))
        self.assertIn("ImportError", reason)

    def test_code_that_hangs(self):
        task, wd = self.workdir("slugify")
        write(os.path.join(wd, "slugify.py"), "def slugify(title):\n    while True:\n        pass\n")
        self.assertEqual(arena.judge(task, wd, timeout=3), (False, 0.0, "code hangs (tests timed out)"))


class ScoreTest(unittest.TestCase):
    def test_pass_earns_a_bonus_for_every_unused_step(self):
        self.assertEqual(arena.score_of(True, 1.0, 4, 12), 124)
        self.assertEqual(arena.score_of(True, 1.0, 1, 12), 133)

    def test_pass_at_or_over_the_step_limit_scores_100(self):
        self.assertEqual(arena.score_of(True, 1.0, 12, 12), 100)
        self.assertEqual(arena.score_of(True, 1.0, 15, 12), 100)

    def test_failure_scores_by_fraction_of_tests_passed(self):
        self.assertEqual(arena.score_of(False, 0.5, 3, 12), 35)
        self.assertEqual(arena.score_of(False, 5 / 6, 3, 12), 58)
        self.assertEqual(arena.score_of(False, 0.0, 3, 12), 0)

    def test_any_pass_beats_any_failure(self):
        worst_pass = arena.score_of(True, 1.0, 99, 12)
        best_fail = arena.score_of(False, 0.999, 0, 12)
        self.assertGreater(worst_pass, best_fail)


class TraitsTest(unittest.TestCase):
    def test_seed_personalities(self):
        t = arena.traits
        self.assertTrue(t(SEEDS["Test-First Tia"])["tests"])
        self.assertTrue(t(SEEDS["Edge-Case Eddie"])["edge"])
        self.assertTrue(t(SEEDS["Careful Carla"])["slow"])
        self.assertTrue(t(SEEDS["Doc Dora"])["slow"])
        for hasty in ("Speedy Sam", "Rewrite Rex", "Lazy Larry"):
            self.assertTrue(t(SEEDS[hasty])["hasty"], hasty)
        self.assertEqual(t(SEEDS["Pirate Pete"]), dict(tests=False, edge=False, slow=False, hasty=False))

    def test_dont_bother_running_cancels_tests(self):
        self.assertFalse(arena.traits("Don't bother running the tests.")["tests"])
        self.assertFalse(arena.traits(SEEDS["Speedy Sam"])["tests"])

    def test_empty_prompt_has_no_traits(self):
        self.assertFalse(any(arena.traits("").values()))


class MockCoachTest(unittest.TestCase):
    ARGS = argparse.Namespace(mock_speed=0)

    def coach(self, *names):
        losers = [{"id": i, "name": n, "prompt": SEEDS[n]} for i, n in enumerate(names)]
        out, cost = arena.mock_coach(losers, [], None, self.ARGS)
        self.assertEqual(cost, 0.0)
        self.assertEqual(set(out), {str(i) for i in range(len(names))})
        return out

    def test_every_loser_keeps_its_name_and_gets_a_lesson(self):
        names = [n for n in SEEDS]
        out = self.coach(*names)
        for i, name in enumerate(names):
            upd = out[str(i)]
            self.assertTrue(upd["prompt"].startswith("You are %s." % name), upd["prompt"])
            self.assertTrue(upd["lesson"])
            self.assertNotEqual(upd["prompt"], SEEDS[name])

    def test_hasty_habits_are_replaced_by_a_missing_good_habit(self):
        new = self.coach("Speedy Sam")["0"]["prompt"]
        self.assertNotIn("smallest edit", new.lower())
        self.assertNotIn("don't bother", new.lower())
        t = arena.traits(new)
        self.assertTrue(t["tests"] or t["edge"], new)

    def test_slow_racers_are_told_to_be_efficient(self):
        upd = self.coach("Careful Carla")["0"]
        self.assertIn("Be efficient", upd["prompt"])
        self.assertNotIn("twice", upd["prompt"])
        self.assertEqual(upd["lesson"], "stop over-reading, act faster")

    def test_racer_with_every_good_habit_is_told_to_stop_when_green(self):
        loser = {"id": 5, "name": "Ace", "prompt": "You are Ace. Run the tests and handle edge cases."}
        out, _ = arena.mock_coach([loser], [], None, self.ARGS)
        self.assertEqual(out["5"]["lesson"], "stop once it's green")
        self.assertIn("Finish as soon as all tests pass.", out["5"]["prompt"])


class ClaudeEnvTest(unittest.TestCase):
    APP_VARS = {
        "CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "claude-desktop", "CLAUDE_CODE_SESSION_ID": "abc",
        "CLAUDE_CODE_MESSAGING_TOKEN": "secret", "CLAUDE_CODE_SIMPLE": "0", "CLAUDE_AGENT_SDK_VERSION": "1.0",
        "CLAUDE_PID": "4242", "CLAUDE_PREVIEW_CLASSIFIER_FLOOR": "x", "CLAUDE_EFFORT": "max",
        "ANTHROPIC_BASE_URL": "http://127.0.0.1:9999",
    }
    USER_VARS = {"PATH": os.environ.get("PATH", ""), "ANTHROPIC_API_KEY": "sk-test",
                 "CLAUDE_CONFIG_DIR": "C:\\cfg", "CLAUDE_CODE_USE_BEDROCK": "1"}

    def env_from(self, parent):
        with mock.patch.dict(os.environ, parent, clear=True):
            return {k.upper(): v for k, v in arena.claude_env().items()}

    def test_strips_the_parent_apps_variables(self):
        env = self.env_from(dict(self.APP_VARS, **self.USER_VARS))
        for k in self.APP_VARS:
            self.assertNotIn(k, env)
        self.assertFalse([k for k in env if k.startswith("CLAUDE_CODE_") and not k.startswith("CLAUDE_CODE_USE_")])

    def test_keeps_the_users_own_settings(self):
        env = self.env_from(dict(self.APP_VARS, **self.USER_VARS))
        for k, v in self.USER_VARS.items():
            self.assertEqual(env.get(k), v, k)

    def test_base_url_is_kept_outside_the_app(self):
        env = self.env_from({"PATH": "x", "ANTHROPIC_BASE_URL": "https://proxy.example", "CLAUDE_EFFORT": "low"})
        self.assertEqual(env.get("ANTHROPIC_BASE_URL"), "https://proxy.example")
        self.assertEqual(env.get("CLAUDE_EFFORT"), "low")

    def test_does_not_touch_os_environ(self):
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            arena.claude_env()
            self.assertEqual(os.environ.get("CLAUDECODE"), "1")


class CoachReplyTest(unittest.TestCase):
    UPD = {"prompt": "You are Rewrite Rex. Read the file first, then edit.", "lesson": "read before rewriting"}

    def parse(self, text, ids=(2,)):
        return arena.parse_coach_reply(text, ids)

    def test_plain_json(self):
        self.assertEqual(self.parse(json.dumps({"2": self.UPD})), {"2": self.UPD})

    def test_fenced_json_with_prose_around_it(self):
        text = "Here are the rewrites:\n```json\n%s\n```\nGood luck to {everyone}!" % json.dumps({"2": self.UPD})
        self.assertEqual(self.parse(text), {"2": self.UPD})

    def test_braces_in_prose_before_the_json(self):
        text = "Coach notes {draft}: " + json.dumps({"2": self.UPD}) + " (end)"
        self.assertEqual(self.parse(text), {"2": self.UPD})

    def test_loose_keys_are_normalised(self):
        for key in ("id=2", "2 (Rewrite Rex)", "racer 2"):
            self.assertEqual(self.parse(json.dumps({key: self.UPD})), {"2": self.UPD}, key)

    def test_list_and_wrapper_shapes(self):
        item = dict(self.UPD, id=2)
        for obj in ([item], {"losers": [item]}, {"racers": {"2": self.UPD}}):
            self.assertEqual(self.parse(json.dumps(obj)), {"2": self.UPD}, obj)

    def test_plain_string_value_becomes_the_prompt(self):
        self.assertEqual(self.parse('{"2": "You are Rex.  Read first."}'),
                         {"2": {"prompt": "You are Rex. Read first.", "lesson": ""}})

    def test_only_known_loser_ids_are_kept(self):
        text = json.dumps({"0": self.UPD, "2": self.UPD, "9": self.UPD})
        self.assertEqual(set(self.parse(text, ids=[2, 3])), {"2"})  # 0 is a winner, 9 doesn't exist

    def test_empty_prompts_are_dropped(self):
        self.assertEqual(self.parse('{"2": {"prompt": "  ", "lesson": "x"}}'), {})

    def test_unusable_replies(self):
        for text in ("", "I can't help with that.", '{"2": {"prompt": "unterminated', "[1, 2, 3]", "{}"):
            self.assertEqual(self.parse(text), {}, text)

    def test_lengths_are_capped(self):
        out = self.parse(json.dumps({"2": {"prompt": "word " * 400, "lesson": "x" * 200}}))
        self.assertLessEqual(len(out["2"]["prompt"]), 700)
        self.assertLessEqual(len(out["2"]["lesson"]), 80)


class RealCoachTest(unittest.TestCase):
    ARGS = argparse.Namespace(max_steps=12, coach_model="haiku", claude="claude")
    TASK = {"text": "Fix slugify.py.", "name": "slugify"}
    WINNERS = [{"id": 0, "name": "Speedy Sam", "score": 127, "steps": 3, "prompt": SEEDS["Speedy Sam"]}]
    LOSERS = [
        {"id": 1, "name": "Careful Carla", "score": 103, "steps": 11, "crash": "",
         "actions": ["Read slugify.py", "Read test_slugify.py"], "prompt": SEEDS["Careful Carla"]},
        {"id": 2, "name": "Rewrite Rex", "score": 35, "steps": 13, "crash": "ran out of steps (limit 12)",
         "actions": ["Write slugify.py", "$ python -c 1 [denied]"], "prompt": SEEDS["Rewrite Rex"]},
    ]

    def run_coach(self, reply):
        with mock.patch.object(arena, "run_claude_text", return_value=(reply, 0.0123)) as fake, \
                mock.patch.object(arena.STATE, "log"):
            out, cost = arena.real_coach(self.LOSERS, self.WINNERS, self.TASK, self.ARGS)
        return out, cost, fake.call_args[0][0]

    def test_rewrites_every_loser_and_reports_cost(self):
        reply = json.dumps({"1": {"prompt": "You are Careful Carla. Read once.", "lesson": "read once"},
                            "2": {"prompt": "You are Rewrite Rex. Edit, then test.", "lesson": "test"}})
        out, cost, prompt = self.run_coach(reply)
        self.assertEqual(set(out), {"1", "2"})
        self.assertEqual(cost, 0.0123)
        self.assertIn("id=2 Rewrite Rex", prompt)
        self.assertIn("ran out of steps", prompt)
        self.assertIn("[denied]", prompt)
        self.assertIn(SEEDS["Speedy Sam"], prompt)

    def test_a_skipped_loser_gets_the_rule_based_lesson(self):
        out, _, _ = self.run_coach('{"2": {"prompt": "You are Rewrite Rex. Test first.", "lesson": "test"}}')
        self.assertEqual(out["2"]["lesson"], "test")
        self.assertIn("Be efficient", out["1"]["prompt"])

    def test_unusable_reply_raises_so_the_game_falls_back(self):
        with self.assertRaises(ValueError):
            self.run_coach("Sorry, I can't produce JSON today.")


def stream(*events):
    return [json.loads(json.dumps(e)) for e in events]


def assistant(msg_id, *blocks, usage=None, error=None):
    """One stream-json event per content block, all repeating the message's usage (as the CLI does)."""
    usage = usage or {"input_tokens": 2, "cache_read_input_tokens": 100, "output_tokens": 3}
    evs = [{"type": "assistant", "message": {"id": msg_id, "content": [b], "usage": usage}} for b in blocks]
    if error:
        evs[-1]["error"] = error
    return evs


def tool(tool_id, name, **inp):
    return {"type": "tool_use", "id": tool_id, "name": name, "input": inp}


class StreamTallyTest(unittest.TestCase):
    def tally(self, events):
        t = arena.StreamTally()
        for ev in events:
            t.feed(ev)
        return t.summary()

    def test_counts_tool_calls_and_marks_denied_ones(self):
        evs = stream(
            {"type": "system", "subtype": "init", "model": "claude-haiku"},
            *assistant("m1", {"type": "thinking", "thinking": ""}, {"type": "text", "text": "Running tests."},
                       tool("t1", "Bash", command='cd "C:\\Temp\\g1\\r0" && python -m unittest -v 2>&1'),
                       tool("t2", "Read", file_path="C:\\Temp\\g1\\r0\\slugify.py")),
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1"}]}},
            *assistant("m2", tool("t3", "Bash", command="python -c 'print(1)'")),
            {"type": "system", "subtype": "permission_denied", "tool_use_id": "t3", "tool_name": "Bash"},
            *assistant("m3", tool("t4", "Edit", file_path="slugify.py")),
            {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "rateLimitType": "five_hour"}},
            {"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0.0044,
             "usage": {"input_tokens": 10, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 5000,
                       "output_tokens": 300}},
        )
        s = self.tally(evs)
        self.assertEqual(s["steps"], 4)
        self.assertEqual(s["actions"], ["$ python -m unittest -v 2>&1", "Read slugify.py",
                                        "$ python -c 'print(1)' [denied]", "Edit slugify.py"])
        self.assertEqual((s["denied"], s["cost"], s["tokens"], s["crash"]), (1, 0.0044, 6310, ""))

    def test_usage_repeated_per_block_is_counted_once_per_message(self):
        t = arena.StreamTally()
        for ev in assistant("m1", {"type": "text", "text": "hi"}, tool("t1", "Read", file_path="a.py"),
                            tool("t2", "Read", file_path="b.py")):
            t.feed(ev)
        self.assertEqual(t.tokens, 105)
        self.assertEqual(t.steps, 2)

    def test_a_repeated_tool_call_event_is_not_a_new_step(self):
        evs = assistant("m1", tool("t1", "Read", file_path="a.py")) * 2
        self.assertEqual(self.tally(evs)["steps"], 1)

    def test_feed_returns_what_the_page_should_show(self):
        t = arena.StreamTally()
        upd = t.feed(assistant("m1", tool("t1", "Grep", pattern="def slugify"))[0])
        self.assertEqual(upd, {"tokens": 105, "steps": 1, "action": "Grep def slugify"})
        self.assertEqual(t.feed({"type": "system", "subtype": "thinking_tokens"}), None)

    def test_crash_reasons(self):
        cases = [
            ([{"type": "result", "subtype": "error_max_turns", "is_error": True}], "ran out of turns"),
            ([{"type": "result", "subtype": "error_during_execution", "is_error": True,
               "errors": ["boom\n  at x"]}], "agent error: boom at x"),
            (assistant("m1", {"type": "text", "text": "Not logged in"}, error="authentication_failed"),
             "claude CLI is not signed in"),
            (assistant("m1", {"type": "text", "text": "slow down"}, error="rate_limit"), "hit the usage limit"),
            ([{"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "rateLimitType": "five_hour"}}],
             "hit the usage limit (five_hour)"),
            ([{"type": "result", "subtype": "success", "is_error": False}], ""),
        ]
        for events, crash in cases:
            self.assertEqual(self.tally(events)["crash"], crash, events)

    def test_first_crash_reason_wins(self):
        evs = assistant("m1", {"type": "text", "text": "x"}, error="authentication_failed") + [
            {"type": "result", "subtype": "success", "is_error": True, "result": "Not logged in"}]
        self.assertEqual(self.tally(evs)["crash"], "claude CLI is not signed in")

    def test_describe_tool(self):
        d = arena.describe_tool
        self.assertEqual(d("Bash", {"command": "cd /tmp/r1; python test_slugify.py"}), "$ python test_slugify.py")
        self.assertEqual(d("Bash", {"command": "cd 'C:\\a b' && python -m unittest"}), "$ python -m unittest")
        self.assertEqual(d("Bash", {"command": "python -m unittest\n  -v"}), "$ python -m unittest -v")
        self.assertEqual(len(d("Bash", {"command": "python " + "x" * 200})), 62)
        self.assertEqual(d("Write", {"file_path": "C:\\Temp\\r0\\roman.py"}), "Write roman.py")
        self.assertEqual(d("Glob", {"pattern": "*.py"}), "Glob *.py")
        self.assertEqual(d("Read", None), "Read ")


class RacerCmdTest(unittest.TestCase):
    ARGS = argparse.Namespace(claude="claude", model="haiku", max_steps=12)

    def test_racers_are_sandboxed_and_never_saved(self):
        racer = {"prompt": SEEDS["Pirate Pete"]}
        cmd = arena.racer_cmd(racer, {"text": "Fix it."}, self.ARGS)
        for flag in ("--no-session-persistence", "--strict-mcp-config", "--disable-slash-commands"):
            self.assertIn(flag, cmd)
        self.assertEqual(cmd[cmd.index("--setting-sources") + 1], "project")
        self.assertEqual(cmd[cmd.index("--append-system-prompt") + 1], SEEDS["Pirate Pete"])
        self.assertEqual(cmd[cmd.index("--max-turns") + 1], "15")
        self.assertEqual(cmd[cmd.index("--tools") + 1], "Read,Edit,Write,Glob,Grep,Bash")

    def test_bash_is_allowlisted_to_running_tests(self):
        cmd = arena.racer_cmd({"prompt": "p"}, {"text": "t"}, self.ARGS)
        bash_rules = [c for c in cmd if c.startswith("Bash")]
        self.assertTrue(bash_rules)
        for rule in bash_rules:
            self.assertRegex(rule, r"^Bash\((python|py) (-m unittest|test_)")
        self.assertNotIn("Bash", cmd)  # never the bare tool, which would allow any command


class ReplayTest(unittest.TestCase):
    def test_replay_plays_every_frame_and_labels_the_mode(self):
        d = tempfile.mkdtemp(prefix="arena-replay-")
        self.addCleanup(shutil.rmtree, d, True)
        path = os.path.join(d, "run.jsonl")
        base = {"mode": "live (haiku)", "racers": [], "log": []}
        with open(path, "w", encoding="utf-8") as f:
            f.write(json.dumps({"t": 0, "state": dict(base, phase="racing", history=[])}) + "\n")
            f.write(json.dumps({"t": 0.01, "state": dict(base, phase="done", history=[{"gen": 1}])}) + "\n\n")
        seen = []
        with mock.patch.dict(arena.STATE.data, clear=True), \
                mock.patch.object(arena.STATE, "update", wraps=arena.STATE.update) as upd:
            arena.replay(path, speed=100)
            seen = [c.args for c in upd.call_args_list]
            final = dict(arena.STATE.data)
        self.assertEqual(len(seen), 2)
        self.assertEqual(final["phase"], "done")
        self.assertEqual(final["mode"], "replay of live (haiku)")
        self.assertEqual(final["history"], [{"gen": 1}])


FAKE_CLAUDE = r'''
import json, sys, time
mode = sys.argv[1]
def emit(ev):
    print(json.dumps(ev), flush=True)
time.sleep({"slowstart": 3, "nostart": 60}.get(mode, 0))  # CLI startup before its init event
emit({"type": "system", "subtype": "init"})
calls = {"ok": 1, "steps": 30, "hang": 1, "quit": 1, "slowstart": 1, "nostart": 1}[mode]
for i in range(calls):
    emit({"type": "assistant", "message": {"id": "m%d" % i, "usage": {"output_tokens": 10},
          "content": [{"type": "tool_use", "id": "t%d" % i, "name": "Read", "input": {"file_path": "a.py"}}]}})
    time.sleep(0.05)
if mode == "hang":
    time.sleep(60)
if mode == "quit":
    sys.exit(3)
emit({"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0.002,
      "usage": {"output_tokens": 10}})
'''


class RunRealRacerTest(unittest.TestCase):
    """run_real_racer against a fake `claude` that prints canned stream-json."""

    def setUp(self):
        d = tempfile.mkdtemp(prefix="arena-fake-")
        self.addCleanup(shutil.rmtree, d, True)
        self.script = os.path.join(d, "fake_claude.py")
        write(self.script, FAKE_CLAUDE)
        self.wd = d
        patcher = mock.patch.dict(arena.STATE.data, {"racers": [{}], "startedAt": time.time()})
        patcher.start()
        self.addCleanup(patcher.stop)

    def race(self, mode, timeout=30, max_steps=3):
        args = argparse.Namespace(max_steps=max_steps, timeout=timeout)
        with mock.patch.object(arena, "racer_cmd", return_value=[sys.executable, self.script, mode]):
            t0 = time.time()
            r = arena.run_real_racer(0, {"prompt": "p"}, {"text": "t"}, self.wd, args)
        return r, time.time() - t0

    def test_clean_finish(self):
        r, _ = self.race("ok")
        self.assertEqual((r["steps"], r["cost"], r["crash"]), (1, 0.002, ""))
        self.assertEqual(arena.STATE.data["racers"][0]["action"], "Read a.py")

    def test_too_many_steps_is_stopped_at_the_limit(self):
        r, secs = self.race("steps", max_steps=3)
        self.assertEqual(r["steps"], 4)
        self.assertEqual(r["crash"], "ran out of steps (limit 3)")
        self.assertLess(secs, 15)

    def test_hanging_racer_times_out(self):
        r, secs = self.race("hang", timeout=2)
        self.assertEqual(r["crash"], "timed out after 2s")
        self.assertLess(secs, 20)

    def test_slow_cli_startup_does_not_count_against_the_racer(self):
        r, _ = self.race("slowstart", timeout=2)  # 3 s to start, then done well within 2 s
        self.assertEqual((r["steps"], r["crash"]), (1, ""))

    def test_a_cli_that_never_starts_is_stopped(self):
        with mock.patch.object(arena, "STARTUP_GRACE", 1):
            r, secs = self.race("nostart", timeout=30)
        self.assertEqual(r["crash"], "claude CLI didn't start within 1s")
        self.assertLess(secs, 15)

    def test_racer_that_quits_without_a_result(self):
        r, _ = self.race("quit")
        self.assertEqual(r["crash"], "agent quit without finishing (exit code 3)")

    def test_missing_claude_binary(self):
        args = argparse.Namespace(max_steps=3, timeout=5)
        with mock.patch.object(arena, "racer_cmd", return_value=[os.path.join(self.wd, "no-such-claude.exe")]):
            r = arena.run_real_racer(0, {"prompt": "p"}, {"text": "t"}, self.wd, args)
        self.assertTrue(r["crash"].startswith("could not start claude"), r["crash"])


def game_args(**kw):
    """The options main() would parse, for driving run_game() and ui_start() directly."""
    base = dict(mock=True, racers=3, gens=2, tasks="slugify,roman,duration", model="haiku", coach_model="haiku",
                max_steps=12, timeout=240, survivors=2, port=0, mock_speed=0.0, replay=None, claude="claude",
                no_serve=True, seed=None, seed_file=None, ui=False, no_browser=True)
    base.update(kw)
    return argparse.Namespace(**base)


class GameTest(unittest.TestCase):
    """run_game() end to end with simulated racers, recording into a temp folder."""

    def setUp(self):
        self.runs = tempfile.mkdtemp(prefix="arena-runs-")
        self.addCleanup(shutil.rmtree, self.runs, True)
        # HERE too: run_game logs the recording path relative to it, and Windows can't relate C: to G:.
        for patcher in (mock.patch.object(arena, "RUNS_DIR", self.runs),
                        mock.patch.object(arena, "HERE", os.path.dirname(self.runs)),
                        mock.patch.dict(arena.STATE.data), mock.patch("builtins.print")):
            patcher.start()
            self.addCleanup(patcher.stop)
        arena.STOP.clear()
        self.addCleanup(arena.STOP.clear)

    def play(self, **kw):
        arena.run_game(game_args(**kw))
        time.sleep(0.6)  # let the recorder write its last frame
        return arena.STATE.data

    def test_seed_mode_starts_every_racer_from_your_prompt(self):
        seed = "You are a careful engineer. Fix the bug."
        s = self.play(seed="  %s  " % seed, racers=3, gens=1)
        self.assertEqual(s["seed"], seed)
        self.assertEqual([r["name"] for r in s["racers"]], ["Copy A", "Copy B", "Copy C"])
        for r in s["racers"]:
            self.assertEqual(r["prompts"][0], {"gen": 1, "prompt": seed})
        self.assertEqual(len({r["color"] for r in s["racers"]}), 3)

    def test_persona_mode_uses_the_built_in_racers(self):
        s = self.play(racers=3, gens=1)
        self.assertEqual(s["seed"], "")
        self.assertEqual([r["name"] for r in s["racers"]], ["Speedy Sam", "Careful Carla", "Rewrite Rex"])

    def test_a_full_game_is_coached_and_recorded(self):
        s = self.play(seed="You are Max. Fix the bug.", racers=4, gens=3)
        self.assertEqual(s["phase"], "done")
        self.assertEqual([h["task"] for h in s["history"]], ["slugify", "roman", "duration"])
        for r in s["racers"]:
            self.assertEqual(len(r["scores"]), 3)
        coached = [p for r in s["racers"] for p in r["prompts"][1:]]
        self.assertTrue(coached, "the losers should have been coached")
        for p in coached:
            self.assertIn(p["gen"], (2, 3))
            self.assertTrue(p["prompt"])
            self.assertTrue(p["lesson"])
        files = os.listdir(self.runs)
        self.assertEqual(len(files), 1, files)
        self.assertTrue(files[0].endswith("-mock.jsonl"))
        with open(os.path.join(self.runs, files[0]), encoding="utf-8") as f:
            last = [json.loads(line) for line in f if line.strip()][-1]["state"]
        self.assertEqual((last["phase"], len(last["history"])), ("done", 3))

    def test_the_top_racers_survive_unchanged(self):
        s = self.play(racers=4, gens=2, survivors=2)
        self.assertEqual(sorted(r["version"] for r in s["racers"]), [1, 1, 2, 2])

    def test_stop_after_this_generation(self):
        race_one = arena.race_one

        def race_then_press_stop(*a):
            race_one(*a)
            arena.STOP.set()
        with mock.patch.object(arena, "race_one", race_then_press_stop):
            s = self.play(racers=2, gens=4)
        self.assertEqual((s["phase"], len(s["history"])), ("done", 1))
        self.assertIn("Stopped from the page after generation 1.", [l["msg"] for l in s["log"]])


class UiStartTest(unittest.TestCase):
    """What the page's Start and Demo buttons turn into."""

    def start(self, req, base=None):
        base = base or game_args(mock=False, racers=6, gens=4, mock_speed=1.0)
        with mock.patch.object(arena, "BASE_ARGS", base), \
                mock.patch.object(arena, "launch", return_value=True) as launch:
            self.assertTrue(arena.ui_start(req))
        target, args = launch.call_args[0]
        self.assertIs(target, arena.run_game)
        return args

    def test_real_run_from_your_prompt(self):
        a = self.start({"seed": "  You are Ada.  ", "mock": False, "racers": 8, "gens": 6})
        self.assertEqual((a.seed, a.mock, a.racers, a.gens, a.demo), ("You are Ada.", False, 8, 6, False))

    def test_defaults_to_a_free_simulated_run_of_the_personalities(self):
        a = self.start({})
        self.assertEqual((a.mock, a.seed, a.racers, a.gens), (True, "", 6, 4))

    def test_limits_are_clamped(self):
        a = self.start({"racers": 50, "gens": -3, "speed": 99, "seed": "x" * 5000})
        self.assertEqual((a.racers, a.gens, a.mock_speed, len(a.seed)), (8, 1, 3.0, 2000))
        a = self.start({"racers": 1, "gens": 99, "speed": 0.01})
        self.assertEqual((a.racers, a.gens, a.mock_speed), (2, 8, 0.1))

    def test_demo_is_always_simulated_and_has_a_prompt(self):
        a = self.start({"demo": True, "mock": False, "racers": 8, "gens": 8})
        self.assertEqual((a.demo, a.mock, a.racers, a.gens, a.seed), (True, True, 6, 4, arena.DEMO_SEED))

    def test_page_choices_do_not_change_the_command_line_options(self):
        base = game_args(mock=False, racers=6, seed=None)
        self.start({"mock": True, "racers": 3, "seed": "You are Ada."}, base=base)
        self.assertEqual((base.mock, base.racers, base.seed), (False, 6, None))


class LaunchTest(unittest.TestCase):
    def test_one_run_at_a_time(self):
        release = threading.Event()
        with mock.patch.dict(arena.RUN, {"thread": None}):
            arena.STOP.set()
            self.assertTrue(arena.launch(release.wait, 5))
            self.assertFalse(arena.STOP.is_set())  # a new run clears an old "stop" request
            self.assertTrue(arena.busy())
            self.assertFalse(arena.launch(release.wait, 5))  # the page shows this as a 409
            release.set()
            arena.RUN["thread"].join(5)
            self.assertFalse(arena.busy())
            self.assertTrue(arena.launch(lambda: None))
            arena.RUN["thread"].join(5)


class ServerTest(unittest.TestCase):
    """The page's HTTP API, on a throwaway port."""

    def setUp(self):
        runs = tempfile.mkdtemp(prefix="arena-runs-")
        self.addCleanup(shutil.rmtree, runs, True)
        with open(os.path.join(runs, "20260101-000000-mock.jsonl"), "w", encoding="utf-8") as f:
            f.write("{}\n")
        for patcher in (mock.patch.object(arena, "RUNS_DIR", runs), mock.patch.dict(arena.RUN, {"thread": None})):
            patcher.start()
            self.addCleanup(patcher.stop)
        srv = arena.ThreadingHTTPServer(("127.0.0.1", 0), arena.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.addCleanup(arena.STOP.clear)
        self.base = "http://127.0.0.1:%d" % srv.server_address[1]

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=5) as r:
            return r.status, r.headers.get("Content-Type"), r.read()

    def post(self, path, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, method="POST", headers={"Content-Type": ctype})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_page_state_and_recordings(self):
        code, ctype, body = self.get("/")
        self.assertEqual(code, 200)
        self.assertIn("text/html", ctype)
        self.assertIn(b"Prompt Evolution", body)
        self.assertIn("phase", json.loads(self.get("/state")[2]))
        self.assertEqual(json.loads(self.get("/runs")[2]),
                         {"runs": [{"file": "20260101-000000-mock.jsonl", "mock": True}], "busy": False})

    def test_unknown_paths_are_404(self):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.get("/secret")
        self.assertEqual(cm.exception.code, 404)
        self.assertEqual(self.post("/nope", {})[0], 404)

    def test_posts_must_be_json(self):  # so a plain cross-site form can't start runs
        self.assertEqual(self.post("/start", {}, ctype="text/plain")[0], 415)
        self.assertEqual(self.post("/start", b"{not json")[0], 400)

    def test_start_then_409_while_a_run_is_going(self):
        with mock.patch.object(arena, "ui_start", side_effect=[True, False]) as start:
            self.assertEqual(self.post("/start", {"seed": "You are Ada.", "mock": True}), (200, {"ok": True, "error": ""}))
            code, body = self.post("/start", {})
        self.assertEqual(code, 409)
        self.assertEqual(body["error"], "a run is already going")
        self.assertEqual(start.call_args_list[0][0][0], {"seed": "You are Ada.", "mock": True})

    def test_replay_only_plays_files_from_the_runs_folder(self):
        for bad in ("../arena.py", "..\\x.jsonl", "nope.jsonl", "20260101-000000-mock.txt", ""):
            self.assertEqual(self.post("/replay", {"file": bad})[0], 400, bad)
        with mock.patch.object(arena, "launch", return_value=True) as launch:
            self.assertEqual(self.post("/replay", {"file": "20260101-000000-mock.jsonl", "speed": 4})[0], 200)
        target, path, speed = launch.call_args[0]
        self.assertIs(target, arena.replay)
        self.assertEqual((os.path.basename(path), speed), ("20260101-000000-mock.jsonl", 4.0))

    def test_stop_after_this_generation(self):
        self.assertEqual(self.post("/stop", {}), (200, {"ok": True, "error": ""}))
        self.assertTrue(arena.STOP.is_set())


if __name__ == "__main__":
    unittest.main()
