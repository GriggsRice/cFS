"""Tool-using variant of run_models.py: the model can look things up in the cFS tree and build and run its tests as often
as it likes inside a time budget, instead of getting one prompt and two repair rounds.

usage: run_tools.py local <lmstudio-model-key> <tag> [--lean] [--set real|osal] [--variant coverage] [unit ...]

Tools: list_dir, read_file, search (read-only, cFS tree), edit_test_file, run_tests. A reply holding a whole file in a
```c block (and no tool call) is a submission: it is built and run and the outcome goes back to the model, with the
source lines and branches not yet covered. The model never gets planted-bug or real-bug results.

Not readable through the tools: NASA's own test file for the file under test, git history, this bench/ directory
(the planted faults, the real-bug patches and earlier results) and (for `--set real`, where the prompt shows no test
from the same app) every NASA test file of that app.

The prompt is the same one run_models.py sends, with the tool instructions in place of its last line. `--lean` leaves
the headers and helper files out of the prompt and lists where they are, for files whose full prompt does not fit.
`--variant coverage` leaves the fourth goal out of the task, as in run_models.py.

Scored like run_models.py: the last version that passed (or, if none did, the last version) gets the full scoring,
and results/<tag>/<unit>/run.json has the same shape, with one entry in `attempts` per version the model had tested.
"""
import json, os, re, subprocess, sys, threading, time, urllib.request
import run_models as rm

BUDGET = 3600        # seconds per file, model time and tool time together
RESULT_CAP = 24000   # characters of one tool result; longer results say how to ask for the rest
CFS = os.path.realpath(rm.CFS)
BENCH_REL = os.path.relpath(os.path.realpath(rm.BENCH), CFS)  # where bench/ is inside the tree, when it is (it is in the fork)

TOOLS = [
    {"name": "list_dir", "description": "List a directory of the cFS source tree. Paths are relative to the repository root, e.g. apps/hk/fsw/src.",
     "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}},
    {"name": "read_file", "description": "Read a file of the cFS source tree, with line numbers. Long files come in parts: pass start_line and end_line.",
     "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "start_line": {"type": "integer"}, "end_line": {"type": "integer"}}, "required": ["path"]}},
    {"name": "search", "description": "Search the cFS source tree for a regular expression (grep -E). Returns matching lines as path:line:text. "
     "Give a path to search one directory or file; the default is the whole tree.",
     "parameters": {"type": "object", "properties": {"pattern": {"type": "string"}, "path": {"type": "string"}}, "required": ["pattern"]}},
    {"name": "edit_test_file", "description": "Replace one piece of text in the test file you last submitted. old_text must occur exactly once. "
     "Use it for small fixes instead of sending the whole file again, then call run_tests.",
     "parameters": {"type": "object", "properties": {"old_text": {"type": "string"}, "new_text": {"type": "string"}}, "required": ["old_text", "new_text"]}},
    {"name": "run_tests", "description": "Build the current test file and run it against the real source file. Returns compiler errors, or failing checks, "
     "or the pass result with the source lines and branches not yet covered.",
     "parameters": {"type": "object", "properties": {}}},
]
TOOL_SPEC = [{"type": "function", "function": t} for t in TOOLS]

HOWTO = """How to work:
- You have tools. `list_dir`, `read_file` and `search` look things up in the cFS source tree; paths are relative to the repository root (for example `{src_rel}`). Check real names, signatures and macro argument counts there instead of guessing.
- To submit the test file, reply with the whole file in a single ```c code block, without a tool call. It is then built and run for you, and you get the compiler errors or the failing checks, or the pass result with the lines and branches of `{src}` that are not covered yet.
- `edit_test_file` changes one piece of the file you last submitted, and `run_tests` builds and runs it again. Use them for small fixes instead of sending the whole file again.
- Keep going until the file builds, every check passes and coverage is complete. Then reply with the single word DONE.
- You have about {minutes} minutes in total."""


def target_paths(app, unit):
    src_rel, test_name = rm.names(app, unit)
    if app == "osal":
        layer = unit.split("-", 1)[0]
        return src_rel, f"osal/src/unit-test-coverage/{layer}/src/{test_name}"
    return src_rel, f"apps/{app}/unit-test/{test_name}"


def denied(rel, app, unit):
    """True for paths the model may not see."""
    # Compared without regard to case: on a file system that ignores case (the macOS default) BENCH/ opens bench/.
    rel = os.path.normpath(rel).strip("/").casefold()
    if any(part.startswith(".git") for part in rel.split("/")):
        return True
    hidden = BENCH_REL.casefold()
    if rel == hidden or rel.startswith(hidden + "/"):  # the answer key: planted faults, real-bug patches, earlier results
        return True
    if rel == target_paths(app, unit)[1].casefold():
        return True
    # for apps whose prompt shows no test file from the same app, the tools do not show one either
    return app != "osal" and app not in rm.EXAMPLE and re.fullmatch(rf"apps/{re.escape(app)}/unit-test/[^/]*_tests\.c", rel) is not None


def resolve(path):
    """Path inside the tree, as (absolute, relative), or (None, reason)."""
    p = re.sub(r"^(\./|/src/|/work/cFS/|cFS/|/)+", "", (path or ".").strip())
    full = os.path.realpath(os.path.join(CFS, p))
    if full != CFS and not full.startswith(CFS + os.sep):
        return None, "That path is outside the cFS source tree."
    return full, os.path.relpath(full, CFS)


def cap(text, hint):
    return text if len(text) <= RESULT_CAP else text[:RESULT_CAP] + f"\n... (cut at {RESULT_CAP} characters; {hint})"


def tool_list_dir(a, app, unit):
    full, rel = resolve(a.get("path"))
    if not full:
        return rel
    if denied(rel, app, unit):
        return f"{rel} is not available in this task."
    if not os.path.isdir(full):
        return f"{rel} is not a directory."
    out = []
    for n in sorted(os.listdir(full)):
        r = os.path.normpath(os.path.join(rel, n))
        if not denied(r, app, unit):
            out.append(n + ("/" if os.path.isdir(os.path.join(full, n)) else ""))
    return cap("\n".join(out) or "(empty)", "list a subdirectory instead")


def tool_read_file(a, app, unit):
    full, rel = resolve(a.get("path"))
    if not full:
        return rel
    if denied(rel, app, unit):
        return f"{rel} is not available in this task."
    if not os.path.isfile(full):
        return f"{rel} is not a file. Use list_dir or search to find the right path."
    lines = open(full, errors="replace").read().split("\n")
    try:
        lo = max(1, int(a.get("start_line") or 1)); hi = min(len(lines), int(a.get("end_line") or len(lines)))
    except (TypeError, ValueError):
        return "start_line and end_line must be whole numbers."
    body = "\n".join(f"{i:5d}  {lines[i - 1]}" for i in range(lo, hi + 1))
    return cap(f"{rel}, lines {lo}-{hi} of {len(lines)}:\n{body}", "read the rest with start_line and end_line")


def tool_search(a, app, unit):
    full, rel = resolve(a.get("path"))
    if not full:
        return rel
    if not a.get("pattern"):
        return "Give a pattern."
    try:
        p = subprocess.run(["grep", "-rnIE", "--exclude-dir=.git", "-e", a["pattern"], rel], cwd=CFS, capture_output=True, text=True, timeout=60, errors="replace")
    except subprocess.TimeoutExpired:
        return "The search took too long. Search a narrower path."
    if p.returncode > 1:
        return "grep could not use that pattern: " + p.stderr.strip()[:300]
    hits = []
    for l in p.stdout.splitlines():
        path, _, rest = l.partition(":")
        path = os.path.normpath(path)
        if not denied(path, app, unit):
            hits.append(f"{path}:{rest}"[:300])
    if not hits:
        return "No matches."
    more = f"\n... ({len(hits) - 120} more matches; narrow the pattern or the path)" if len(hits) > 120 else ""
    return cap("\n".join(hits[:120]) + more, "narrow the pattern or the path")


def quick_score(app, unit, test_path, out_path):
    """Build, run and coverage only, with the uncovered lines: what the model is told. No planted or real bugs."""
    return rm.run_scorer(app, unit, test_path, out_path, ["--detail"], timeout=1800)


def describe(s, app, unit):
    """What the model is told about one build-and-run."""
    src = os.path.basename(rm.names(app, unit)[0])
    if s.get("scorer_failed"):
        return "The build system failed for a reason unrelated to your file. Try run_tests again."
    if not s.get("built"):
        return f"The test file did not build. Compiler and linker errors:\n\n{s.get('build_errors', '')[:7000]}"
    r = s["run"]
    if r.get("timeout"):
        return "The test file built, but the test program did not finish within 60 seconds (possibly an endless loop)."
    if not r.get("summary"):
        return f"The test file built, but the test program crashed before finishing (exit code {r.get('rc')}). Last output:\n{r.get('tail', '')[-1200:]}"
    cov, unc = s.get("coverage") or {}, s.get("uncovered") or {}
    gaps = ""
    if unc.get("lines_not_run"):
        gaps += f"\nLines of {src} not run:\n  " + "\n  ".join(unc["lines_not_run"])
    if unc.get("branches_not_taken"):
        gaps += f"\nLines of {src} with a branch never taken:\n  " + "\n  ".join(unc["branches_not_taken"])
    covered = f"Coverage of {src}: {cov.get('lines')}% of lines, {cov.get('branches_taken')}% of branches.{gaps}"
    if not s.get("passes"):
        note = "" if r["failed"] else " (TSF lines are test-setup failures: a stub was asked for a value the test did not supply, and they fail the run.)"
        return (f"The test file built, but {r['failed']} of {r['total']} checks failed against the real `{src}`{note}:\n\n{r['fail_lines'][:4000]}\n\n"
                f"The source file is correct; fix the tests.\n{covered}")
    return f"The test file built and all {r['total']} checks pass.\n{covered}"


def build_prompt(app, unit, lean, variant="full"):
    src_rel, test_rel = target_paths(app, unit)
    src, test = os.path.basename(src_rel), os.path.basename(test_rel)
    plain = rm.task_text(variant, src, test)
    assert plain.endswith(rm.LAST)
    task = plain[:-len(rm.LAST)] + HOWTO.format(src_rel=src_rel, src=src, minutes=BUDGET // 60)
    if not lean:
        full = rm.build_prompt(app, unit, variant)
        assert full.endswith(plain)
        return full[:-len(plain)] + task
    if app == "osal":
        layer, name = unit.split("-", 1)
        cov = "osal/src/unit-test-coverage"
        where = (f"- OSAL headers: osal/src/os/inc, osal/src/os/shared/inc, osal/src/os/{layer}/inc\n"
                 f"- test support: {cov}/{layer}/src/os-{layer}-coveragetest.h, {cov}/ut-stubs (stubs, handlers and, for non-shared layers, the OCS_ override headers), {cov}/{layer}/adaptors\n"
                 f"- a test file for a different source file, as a style example: {cov}/{layer}/src/coveragetest-mutex.c\n- UT-Assert itself: osal/ut_assert/inc")
        guide = rm.OSAL_GUIDE
    else:
        ex = "apps/hk/unit-test/hk_cmds_tests.c"
        if app in rm.EXAMPLE:
            ex = f"apps/{app}/unit-test/{rm.EXAMPLE[app] if rm.EXAMPLE[app] != unit else rm.ALT_EXAMPLE[app]}_tests.c"
        where = (f"- the app's headers: apps/{app}/fsw/inc, apps/{app}/fsw/src, apps/{app}/config\n"
                 f"- the app's test helpers (setup, teardown, shared buffers): apps/{app}/unit-test/utilities\n- stubs for the app's other source files: apps/{app}/unit-test/stubs\n"
                 f"- a test file for a different source file, as a style example: {ex}\n- cFE headers and stubs: cfe/modules/*/fsw/inc, cfe/modules/*/ut-stubs, cfe/modules/core_api\n- UT-Assert itself: osal/ut_assert/inc")
        guide = rm.GUIDE
    return f"{guide}\nNothing else is shown here; read what you need with the tools. Where things are:\n{where}\n\n--- {src_rel} (THE FILE UNDER TEST) ---\n{rm.read(src_rel)}\n\n{task}"


def chat(model, messages, deadline):
    body = {"model": model, "messages": messages, "tools": TOOL_SPEC, "max_tokens": rm.MAX_TOKENS, "stream": True, "stream_options": {"include_usage": True},
            **json.loads(os.environ.get("LOCAL_SAMPLING") or '{"temperature": 0}')}
    req = urllib.request.Request(rm.URL, json.dumps(body).encode(), {"Content-Type": "application/json"})
    start = time.time(); stop_at = min(start + rm.TIME_CAP, deadline)
    usage = finish = None; text = ""; thoughts = []; calls = {}
    with urllib.request.urlopen(req, timeout=rm.TIME_CAP + 60) as resp:
        for line in resp:
            if time.time() > stop_at:
                finish = "time_cap"; break
            if not line.startswith(b"data: {"):
                continue
            d = json.loads(line[6:]); usage = d.get("usage") or usage
            if d.get("error"):
                raise RuntimeError(str(d["error"])[:500])
            for c in d.get("choices") or []:
                delta = c.get("delta") or {}
                text += delta.get("content") or ""
                thoughts.append(delta.get("reasoning_content") or delta.get("reasoning") or "")
                for tc in delta.get("tool_calls") or []:
                    slot = calls.setdefault(tc.get("index", 0), {"id": "", "name": "", "arguments": ""})
                    f = tc.get("function") or {}
                    slot["id"] = tc.get("id") or slot["id"]; slot["name"] = f.get("name") or slot["name"]; slot["arguments"] += f.get("arguments") or ""
                finish = c.get("finish_reason") or finish
    calls = [calls[i] for i in sorted(calls)]
    if not calls:  # a model without native tool calling may write the call into its text
        for n, m in enumerate(re.finditer(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", text, re.S)):
            try:
                j = json.loads(m[1])
                calls.append({"id": f"text{n}", "name": j.get("name", ""), "arguments": json.dumps(j.get("arguments") or j.get("parameters") or {})})
            except ValueError:
                pass
        if calls:
            text = re.sub(r"<tool_call>.*?</tool_call>", "", text, flags=re.S).strip()
    for n, c in enumerate(calls):
        c["id"] = c["id"] or f"call{n}"
    u = usage or {}
    return {"text": text, "calls": calls, "thoughts": "".join(thoughts), "finish": finish, "seconds": round(time.time() - start, 1),
            "input_tokens": u.get("prompt_tokens"), "output_tokens": u.get("completion_tokens")}


def run_target(model, tag, app, unit, lean, chat=chat, variant="full"):
    d = rm.result_dir(tag, unit)
    done = os.path.join(d, "run.json")
    record = rm.finished(d, variant)
    if record:
        return record
    os.makedirs(d, exist_ok=True)
    prompt = build_prompt(app, unit, lean, variant)
    messages = [{"role": "user", "content": prompt}]
    start = time.time(); deadline = start + BUDGET
    state = {"code": None, "dirty": False, "last_version": start, "last_result": None}
    versions, turns, ended, nudged = [], [], None, False
    asked, stale_turns = {}, 0   # identical lookups made so far; turns in a row that only repeated them

    def test_now():
        """Builds and runs the current file as a new version; returns what the model is told."""
        n = len(versions) + 1
        path = os.path.join(d, f"attempt{n}.c")
        open(path, "w").write(state["code"])
        s = quick_score(app, unit, path, os.path.join(d, f"attempt{n}.quick.json"))
        r = s.get("run") or {}
        now = time.time()
        versions.append({"seconds": round(now - state["last_version"], 1), "test_lines": state["code"].count("\n"), "built": bool(s.get("built")),
                         "passes": bool(s.get("passes")), "checks": r.get("total"), "failed": r.get("failed"), "coverage": s.get("coverage"),
                         "mutants": None, "real_bugs": None, "no_code": False, "scorer_failed": bool(s.get("scorer_failed"))})
        state["last_version"], state["dirty"] = now, False
        state["last_result"] = describe(s, app, unit)
        print(tag, unit, f"version {n}", {k: versions[-1][k] for k in ("built", "passes", "checks", "failed", "coverage")}, f"at {(now - start) / 60:.1f} min", flush=True)
        return state["last_result"]

    def lookup(fn, c, args):
        """A lookup tool, with a guard against asking the identical question over and over."""
        key = (c["name"], json.dumps(args, sort_keys=True))
        asked[key] = asked.get(key, 0) + 1
        if asked[key] >= 3:
            return (f"You have made this exact call {asked[key]} times and the result does not change. Do not make it again. "
                    "Use what you already have: submit the test file in a single ```c code block, or look up something different.")
        out = fn(args, app, unit)
        return out if asked[key] == 1 else "(You made this exact call before; the result is the same.)\n" + out

    while True:
        if time.time() >= deadline:
            ended = "budget"; break
        try:
            r = chat(model, messages, deadline)
        except Exception as e:
            ended = "error: " + repr(e)[:400]; break
        n_turn = len(turns) + 1
        if r["thoughts"]:
            open(os.path.join(d, f"turn{n_turn}.think.txt"), "w").write(r["thoughts"])
        turns.append({"seconds": r["seconds"], "input_tokens": r["input_tokens"], "output_tokens": r["output_tokens"], "finish": r["finish"],
                      "reasoning_chars": len(r["thoughts"]), "calls": [c["name"] for c in r["calls"]]})
        if r["finish"] == "time_cap":
            ended = "budget" if time.time() >= deadline else "reply_time_cap"; break
        msg = {"role": "assistant", "content": r["text"]}
        results = []
        for c in r["calls"]:
            try:
                args = json.loads(c["arguments"] or "{}")
                assert isinstance(args, dict)
            except (ValueError, AssertionError):
                args, c["arguments"] = None, "{}"
            if args is None:
                out = "The arguments of that call were not valid JSON. Send the call again."
            elif c["name"] == "list_dir":
                out = lookup(tool_list_dir, c, args)
            elif c["name"] == "read_file":
                out = lookup(tool_read_file, c, args)
            elif c["name"] == "search":
                out = lookup(tool_search, c, args)
            elif c["name"] == "edit_test_file":
                old, new = args.get("old_text"), args.get("new_text")
                if state["code"] is None:
                    out = "There is no test file yet. Submit the whole file first, in a single ```c code block without a tool call."
                elif not isinstance(old, str) or not isinstance(new, str) or not old:
                    out = "Give old_text and new_text."
                elif state["code"].count(old) != 1:
                    out = f"old_text occurs {state['code'].count(old)} times in the test file; it must occur exactly once. Nothing was changed."
                else:
                    state["code"] = state["code"].replace(old, new); state["dirty"] = True
                    out = "Changed. Call run_tests to build and run the file."
            elif c["name"] == "run_tests":
                if state["code"] is None:
                    out = "There is no test file yet. Submit the whole file first, in a single ```c code block without a tool call."
                elif versions and not state["dirty"]:
                    out = "The test file has not changed since the last run, so the result is the same:\n\n" + state["last_result"]
                else:
                    out = test_now()
            else:
                out = f"There is no tool named {c['name']!r}. The tools are list_dir, read_file, search, edit_test_file and run_tests."
            results.append({"role": "tool", "tool_call_id": c["id"], "content": out})
        if r["calls"]:
            msg["tool_calls"] = [{"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments"]}} for c in r["calls"]]
            messages += [msg] + results
            # a model that answers every warning with the same call again is stuck; stop instead of burning the hour
            stale_turns = stale_turns + 1 if all(x["content"].startswith("You have made this exact call") for x in results) else 0
            if stale_turns >= 15:
                ended = "stuck_repeating"; break
            continue
        stale_turns = 0
        messages.append(msg)
        code = rm.extract(r["text"])
        if code.strip():  # a whole file in the reply is a submission
            state["code"] = code
            messages.append({"role": "user", "content": test_now() + "\n\nCarry on, or reply DONE when there is nothing left to improve."})
        elif state["code"] is None and not nudged:
            nudged = True
            messages.append({"role": "user", "content": "There is no test file yet. Submit the whole file in a single ```c code block, without a tool call."})
        elif state["dirty"]:  # edits made but never tested: test them so the final file has a result
            messages.append({"role": "user", "content": test_now() + "\n\nCarry on, or reply DONE when there is nothing left to improve."})
        else:
            ended = "done" if state["code"] is not None else "no_file"; break

    if state["code"] is not None and state["dirty"]:
        test_now()
    record = {"model": model, "app": app, "unit": unit, "prompt_chars": len(prompt), "mode": "tools" + ("-lean" if lean else ""), "variant": variant, "ended": ended,
              "sampling": os.environ.get("LOCAL_SAMPLING"), "budget_s": BUDGET, "wall_s": round(time.time() - start, 1), "turns": turns, "versions": len(versions),
              "tool_calls": {name: sum(t["calls"].count(name) for t in turns) for name in [t["name"] for t in TOOLS]},
              "output_tokens": sum(t["output_tokens"] or 0 for t in turns), "attempts": versions}
    if not versions:
        record["attempts"] = [{"seconds": round(time.time() - start, 1), "built": False, "passes": False, "no_code": True, "coverage": None, "mutants": None, "real_bugs": None}]
    else:
        passing = [i for i, v in enumerate(versions) if v["passes"]]
        pick = passing[-1] if passing else len(versions) - 1
        record["scored_version"] = pick + 1
        if versions[pick]["passes"]:  # the full scoring: planted bugs and real bugs
            s = rm.score(app, unit, os.path.join(d, f"attempt{pick + 1}.c"), os.path.join(d, f"attempt{pick + 1}.json"))
            final = dict(versions[pick], seconds=0, passes=bool(s.get("passes")), flaky=bool(s.get("flaky")), coverage=s.get("coverage"), mutants=s.get("mutants"),
                         mutant_reasons=s.get("mutant_reasons"), real_bugs=s.get("real_bugs"), scorer_failed=bool(s.get("scorer_failed")))
        else:
            final = dict(versions[pick], seconds=0)
        if pick == len(versions) - 1:
            final["seconds"] = versions[pick]["seconds"]; record["attempts"] = versions[:-1] + [final]
        else:  # a later version was worse: the scored one goes last, where the tabulator looks
            record["attempts"] = versions + [final]
        # time after the last version (the model reading results and replying DONE) belongs to the file too
        record["attempts"][-1]["seconds"] = round(record["attempts"][-1]["seconds"] + max(0.0, record["wall_s"] - sum(v["seconds"] for v in versions)), 1)
        a = record["attempts"][-1]
        print(tag, unit, "final", {k: a.get(k) for k in ("built", "passes", "checks", "failed", "coverage")}, "bugs",
              a.get("mutants") and f"{a['mutants'].count('killed')}/{len(a['mutants'])}", "real", a.get("real_bugs"), "ended", ended, f"{record['wall_s'] / 60:.1f} min", flush=True)
    json.dump(record, open(done, "w"), indent=1)
    return record


def main():
    if len(sys.argv) < 4:
        raise SystemExit(__doc__)
    kind, model, tag = sys.argv[1:4]
    if kind != "local":
        raise SystemExit("only local models so far")
    opts, units = rm.arguments(sys.argv[4:], flags=("--lean",))
    lean, variant = bool(opts.get("lean")), opts["variant"]
    if opts["set"] == "defect" or variant == "interface":
        raise SystemExit("the tools show the model the whole source file, so run_tools.py has no interface variant and no defect set")
    targets = [(j["app"], j["unit"]) for j in rm.jobs(opts, units)]
    if os.environ.get("LOCAL_URL"):  # a server someone else manages: no loading, no memory watch
        for app, unit in targets:
            run_target(model, tag, app, unit, lean, variant=variant)
        return
    if "No models are currently loaded" not in str(subprocess.run([rm.LMS, "ps"], capture_output=True, text=True)):
        raise SystemExit("another model is loaded; not starting")
    state = {}

    def start():
        """Loads the model and starts the same memory safety stop as run_models.py."""
        before, stop, aborted = rm.memory(), threading.Event(), []

        def watch():
            while not stop.is_set():
                m = rm.memory()
                if m["free_pct"] < 10 or m["swap_mb"] > before["swap_mb"] + 4096:
                    aborted.append(m); subprocess.run([rm.LMS, "unload", "--all"], capture_output=True, timeout=120); return
                stop.wait(2)
        w = threading.Thread(target=watch); w.start()
        state.update(stop=stop, aborted=aborted, thread=w)
        p = subprocess.run([rm.LMS, "load", model, "-c", str(rm.CONTEXT), "--parallel", "1", "-y"], capture_output=True, text=True, timeout=900)
        if p.returncode:
            raise SystemExit("load failed: " + (p.stdout + p.stderr)[-800:])

    def finish():
        state["stop"].set(); state["thread"].join()
        subprocess.run([rm.LMS, "unload", "--all"], capture_output=True, timeout=120)

    start()
    try:
        for app, unit in targets:
            run_target(model, tag, app, unit, lean, variant=variant)
            if state["aborted"]:  # unloaded part-way through this file, so its result is not a real score: set it aside, reload, go on
                print(tag, unit, "stopped by memory safety check", state["aborted"][0], flush=True)
                os.makedirs(os.path.join(rm.BENCH, "results", "_aborted"), exist_ok=True)
                os.rename(os.path.join(rm.BENCH, "results", tag, unit), os.path.join(rm.BENCH, "results", "_aborted", f"{tag}_{unit}_{int(time.time())}"))
                finish(); time.sleep(60); start()
    finally:
        finish()


if __name__ == "__main__":
    main()
