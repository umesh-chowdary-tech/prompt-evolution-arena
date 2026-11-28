# Prompt Evolution Arena

Several coding agents race to fix the same bug, each steered by a different system prompt.
The ones that crash get coached, the winners survive, and over a few generations the prompts
measurably get better. It's the "many dinos learning in parallel" demo, but for agent prompts.

**Hackathon category:** Agent Quality & Evals. It combines these problem statements:

| # | Statement | How the arena covers it |
|---|---|---|
| 52 | Mini Eval Suite for Your Repo | 3 small bug-fix tasks with checkable outcomes, run headlessly |
| 60 | Prompt A/B Testing Board | every racer is a prompt variant; versions are tracked and compared |
| 55 | Steps-to-Solve Efficiency Metric | fewer tool-call steps = higher score |
| 54 | LLM-as-Judge Session Grader | an LLM coach reads each crash and rewrites the losing prompts |

## How a generation works

1. **Race.** Every racer runs `claude -p` (Haiku) on the same task in its own temp folder.
   The page shows each step (tool call) as the runner moving toward the finish line.
2. **Judge.** The visible tests are restored and **hidden tests** are added, so racers can't
   just game the examples. Score = `100 + 3 × (unused steps)` if all tests pass,
   otherwise `70 × fraction of tests passed`.
3. **Select.** The top 2 survive unchanged.
4. **Coach.** One LLM call reads every loser's crash reason and action list (with denied
   commands flagged), plus the winners' prompts, and writes each loser an improved prompt with a
   short "lesson learned". If the reply has no usable JSON, a rule-based coach steps in.
5. Next generation, next task (tasks rotate so prompts must generalise).

The page explains itself while it runs:
- A **narrator line** says what's happening in plain words.
- A **Race → Judge → Survive → Coach** strip lights up the current step.
- **Prompt evolution**, at the top, shows every prompt the coach just rewrote: old → new as a word diff (removed words red, added words green), the lesson learned, and the score before → after. Click a racer to see its full history.
- **"Is it learning?"** charts the pass rate and average score per generation.
- A **Results** card at the end shows the improvement and the best prompt, with a Copy button.

## Run it

**Easiest:** double-click `Start Arena.bat` in this folder. Your browser opens the arena, and everything runs from the page:
- **▶ Demo:** a one-minute narrated walkthrough with simulated agents, made for showing others.
- **Start a run:**
  - Type your own starting prompt, or leave it empty for the 6 built-in personalities.
  - Pick Mock or Real (live Claude Haiku), and set racers, generations and speed.
  - Press Start. **Stop after this generation** ends a run early.
- **Replay a recording:** play back any earlier run, including the real Haiku runs.

From a terminal, if you prefer:

```powershell
cd "G:\Personal Projects\TEST\arena"
python arena.py                   # opens the page (same as Start Arena.bat)
python arena.py --mock            # a simulated run straight away, no LLM calls
python arena.py --racers 6 --gens 4   # a real run straight away (needs the claude CLI signed in)
python arena.py --replay runs\<file>.jsonl   # replay a recorded run on stage
python arena.py --seed "<prompt>" # every racer starts from your own prompt, then they evolve apart
python -m unittest test_arena -v  # engine tests (no LLM calls)
```

Then open http://localhost:4900. If that port is busy, the script picks the next free one and
prints it.

Real mode needs the `claude` CLI signed in. From a normal terminal window, run
`claude auth login`, then confirm that `claude auth status` shows `"loggedIn": true`. The script
checks this before racing and tells you on the page if it isn't. Racers get a cleaned environment,
so starting the arena from inside a Claude Code or desktop-app session still uses your own CLI login.

Useful options: `--racers 6`, `--gens 4`, `--tasks slugify,roman,duration`, `--max-steps 12`,
`--model haiku`, `--coach-model haiku`, `--timeout 240`, `--survivors 2`, `--mock-speed 0.4`.
Plain Python 3.10+ standard library; nothing to install.

## Safety and fairness

- Racers only get `Read, Edit, Write, Glob, Grep, Bash`, and Bash is allowlisted to running
  tests (`python -m unittest…`, `python test_…`). The CLI still allows read-only commands such as
  `ls` and `cat`; everything else is denied in headless mode and shows up as `[denied]`.
- A racer is stopped when it goes past the step limit or the `--timeout`, and so are any
  processes it started.
- Each racer works in its own folder under your temp directory, which is deleted at the end.
- The judge runs model-written Python (that's how tests work), so only use toy tasks like these.
- Racer runs use `--no-session-persistence` and run outside this folder, so they are not saved as
  sessions and are not uploaded by the hackathon sync script.

## Files

| Path | What |
|---|---|
| `arena.py` | engine: races, judge, coach, recorder, replay, and the live HTTP server |
| `index.html` | the live arena page (polls `/state` twice a second) |
| `tasks/<name>/` | `task.txt` prompt, buggy module, visible `test_*.py`, `hidden_test.py` |
| `runs/*.jsonl` | recordings of each run, used by `--replay` |
| `test_arena.py` | engine tests: judge, scoring, coaches, stream-json parsing, racer timeouts (stdlib only) |

## Status

Real mode works end to end (claude CLI 2.1.332; racers and coach on `haiku`, which resolved to
`claude-haiku-5-5`). Full run with `--racers 6 --gens 4`, recorded in
`runs/20261128-161026.jsonl` (replay it with `--replay` as the demo fallback):

| Gen | Task | Pass rate | Avg steps | Avg score | Racing | Coaching | Racers' cost |
|---|---|---|---|---|---|---|---|
| 1 | slugify | 100% | 5.0 | 121.0 | 33 s | 10 s | $0.0176 |
| 2 | roman | 100% | 3.5 | 125.5 | 27 s | 13 s | $0.0149 |
| 3 | duration | 100% | 3.7 | 125.0 | 30 s | 6 s | $0.0198 |
| 4 | slugify | 100% | 3.5 | 125.5 | 21 s | | $0.0144 |

The whole run took 2.5 minutes and cost $0.071: $0.067 for 24 racer runs (about $0.003 each) plus
$0.004 for 3 coach calls.

What it shows:

- Haiku 5.5 fixes all three bugs on its first try, so the real pass rate stays at 100%. The
  learning shows up in steps and score instead. Generation 4 reruns generation 1's task: average
  steps went 5.0 → 3.5 and average score 121.0 → 125.5.
- The 4 coached racers averaged 118.0 in generation 1 and 124.0 in generation 4 (Careful Carla
  112 → 121 → 124 → 124). The 2 uncoached survivors also moved by −3 and +6 between those two
  slugify runs, so one run is suggestive, not proof.
- The coach learns from real crash data. Denied Bash commands are flagged `[denied]` in each
  racer's action list, and the coach turned them into lessons like "never retry denied commands".
- A smaller check run (`--racers 3 --gens 2`, `runs/20261128-160608.jsonl`) passed 100% both
  generations, average score 119 → 130, in 65 s for $0.018.
- Mock mode (no LLM calls) still shows a pass-rate climb: 17% → 50% → 67% → 67%, average score
  60.5 → 88.7 → 102.2 → 96.2.
- Engine tests: `python -m unittest test_arena -v` runs 52 tests in about 12 s with no LLM calls.

## Next steps

- Make the race hard enough for real racers to fail, so the pass-rate chart can climb: tougher
  tasks or a tighter step limit (for example `--max-steps 5`).
- More tasks, and an LLM-judge pass that also scores code quality, not just tests.
