"""Asks a model to write cFS unit tests, scores them in the build container, and allows repair rounds.

usage: run_models.py local  <lmstudio-model-key> <tag> [--set real|osal|defect] [--variant coverage|interface] [unit ...]
       run_models.py claude <claude-model-id>    <tag> [--set real|osal|defect] [--variant coverage|interface] [unit ...]

The default set is ten hk/md files scored with planted bugs. `--set real` is the files in realbugs/, which are also scored
against real bugs from cFS history; there the style example comes from a different app, so the model never sees a NASA
test file from the app it is writing tests for. `--set osal` is the OSAL files with real bugs (realbugs/shared-*.json and
vxworks-*.json); there the example is NASA's test for a different OSAL file.

`--variant` changes what the model is told, to see where its results come from:
  coverage    the task without its fourth goal (check behaviour precisely so an introduced bug fails a test): the model is
              asked for what NASA's engineers were asked for, a file that builds, passes and covers the source
  interface   the function bodies of the file under test are not shown, and the app's requirements are: the tests have to
              come from what the code should do, not from reading what it does

`--set defect` shows the model the source with one real bug put back (one run per bug in realbugs/), with the requirements,
and does not tell it the source is correct. Its tests are then run against the faulty and the fixed source: a check that
fails on the first and passes on the second found the bug; one that does the opposite wrote the bug into the tests.
"""
import fcntl, glob, hashlib, json, os, re, subprocess, sys, threading, time, urllib.request

BENCH = os.path.dirname(os.path.abspath(__file__))
TOP = os.path.dirname(BENCH)
# the cFS tree: beside bench/ on the machine this was written on, or the repository root when bench/ is inside the fork
CFS = os.environ.get("CFS_SRC") or (os.path.join(TOP, "cFS") if os.path.isdir(os.path.join(TOP, "cFS")) else TOP)
IMAGE = os.environ.get("CFS_IMAGE", "cfs-bench:1")
LMS = os.path.expanduser("~/.lmstudio/bin/lms")
# LOCAL_URL names any OpenAI-compatible chat endpoint; with it set, nothing is loaded or unloaded through LM Studio
URL = os.environ.get("LOCAL_URL", "http://localhost:1234/v1/chat/completions")
TARGETS = [("hk", "hk_cmds"), ("hk", "hk_dispatch"), ("hk", "hk_app"), ("hk", "hk_utils"), ("md", "md_dispatch"), ("md", "md_utils"),
           ("md", "md_dwell_pkt"), ("md", "md_dwell_tbl"), ("md", "md_cmds"), ("md", "md_app")]
_REAL = [json.load(open(f)) for f in sorted(glob.glob(os.path.join(BENCH, "realbugs", "*.json")))]
REAL_TARGETS = [(d["app"], d["unit"]) for d in _REAL if d["app"] != "osal"]
OSAL_TARGETS = [(d["app"], d["unit"]) for d in _REAL if d["app"] == "osal"]  # units are "<layer>-<name>", e.g. shared-queue
EXAMPLE = {"hk": "hk_cmds", "md": "md_utils"}
ALT_EXAMPLE = {"hk": "hk_dispatch", "md": "md_dispatch"}
VARIANTS = ("full", "coverage", "interface", "defect")
REPAIRS = 2
CONTEXT, MAX_TOKENS, TIME_CAP = 131072, -1, 1800  # no reply cap for local models: only the context window and the time limit bound a reply

GUIDE = """You are writing a unit test file for NASA's core Flight System (cFS), in C, using its UT-Assert framework.

How cFS coverage tests work:
- The test file is compiled and linked with ONE real source file (the file under test). Every other function is a stub: all cFE, OSAL and PSP calls, and the functions from the app's other source files.
- A stub returns 0 (CFE_SUCCESS) by default and records how often it was called. Control stubs with:
    UT_SetDefaultReturnValue(UT_KEY(Func), value);      /* every call returns value */
    UT_SetDeferredRetcode(UT_KEY(Func), n, value);      /* the n-th call from now returns value, once */
    UT_SetDataBuffer(UT_KEY(Func), &data, sizeof(data), false);   /* data the stub copies to its output argument */
    UT_SetHookFunction(UT_KEY(Func), HookFn, UserObj);  /* int32 HookFn(void *UserObj, int32 StubRetcode, uint32 CallCount, const UT_StubContext_t *Context) */
    UT_SetHandlerFunction(UT_KEY(Func), HandlerFn, UserObj); /* void HandlerFn(void *UserObj, UT_EntryKey_t FuncKey, const UT_StubContext_t *Context) */
    UT_GetStubCount(UT_KEY(Func));
- Assertions include UtAssert_INT32_EQ(actual, expected), UtAssert_UINT32_EQ, UtAssert_BOOL_TRUE(x), UtAssert_BOOL_FALSE(x), UtAssert_True(cond, "printf-style description", ...), UtAssert_NULL(p), UtAssert_NOT_NULL(p), UtAssert_ADDRESS_EQ(a, b), UtAssert_STRINGBUF_EQ(s1, n1, s2, n2), UtAssert_STUB_COUNT(Func, count), UtAssert_VOIDCALL(call), UtAssert_MIR("reason").
- The file must define `void UtTest_Setup(void)` and register each test there with UtTest_Add(TestFn, SetupFn, TeardownFn, "name"). Use the app's setup and teardown helpers shown below. Do not define main().
- The build treats warnings as errors.
"""

OSAL_GUIDE = """You are writing a unit test file for NASA's OSAL (the Operating System Abstraction Layer used by cFS), in C, using its UT-Assert framework.

How OSAL coverage tests work:
- The test file is compiled and linked with ONE real source file (the file under test). Every other function is a stub.
  For a shared-layer file (osapi-*.c) the stubs are the OS-specific `*_Impl` functions and the functions of the other shared-layer files, such as the object ID map (OS_ObjectIdGetById, OS_ObjectIdAllocateNew, OS_ObjectIdFinalizeNew, ...).
  For a vxworks file (os-impl-*.c) the stubs are the shared layer and the VxWorks and C library: the source is compiled against override headers that rename every library call, type and constant with an `OCS_` prefix (taskSpawn becomes OCS_taskSpawn), and each OCS_ function is a stub.
- A stub returns 0 (OS_SUCCESS) by default unless a handler shown below says otherwise, and records how often it was called. Control stubs with:
    UT_SetDefaultReturnValue(UT_KEY(Func), value);      /* every call returns value */
    UT_SetDeferredRetcode(UT_KEY(Func), n, value);      /* the n-th call from now returns value, once */
    UT_SetDataBuffer(UT_KEY(Func), &data, sizeof(data), false);   /* data the stub copies to its output argument */
    UT_SetHookFunction(UT_KEY(Func), HookFn, UserObj);  /* int32 HookFn(void *UserObj, int32 StubRetcode, uint32 CallCount, const UT_StubContext_t *Context) */
    UT_SetHandlerFunction(UT_KEY(Func), HandlerFn, UserObj); /* void HandlerFn(void *UserObj, UT_EntryKey_t FuncKey, const UT_StubContext_t *Context) */
    UT_GetStubCount(UT_KEY(Func)); UT_ClearDefaultReturnValue(UT_KEY(Func)); UT_ResetState(UT_KEY(Func));
- Assertions include OSAPI_TEST_FUNCTION_RC(call, expected), UtAssert_INT32_EQ(actual, expected), UtAssert_UINT32_EQ, UtAssert_BOOL_TRUE(x), UtAssert_BOOL_FALSE(x), UtAssert_True(cond, "printf-style description", ...), UtAssert_NULL(p), UtAssert_NOT_NULL(p), UtAssert_ADDRESS_EQ(a, b), UtAssert_STUB_COUNT(Func, count), UtAssert_VOIDCALL(call), UtAssert_MIR("reason").
- The file must define `void Osapi_Test_Setup(void)`, `void Osapi_Test_Teardown(void)` and `void UtTest_Setup(void)`, and register each test in UtTest_Setup with ADD_TEST(name), which registers the function Test_<name>. Do not define main().
- The build treats warnings as errors.
"""

TASK = """Write the complete contents of `{test}`, the unit test file for `{src}`.

Goals, in order:
1. It compiles and links without warnings.
2. Every test passes against the real, unmodified `{src}`.
3. It executes every line and takes every branch of `{src}`.
4. It checks behaviour precisely (return values, counters, state changes, event IDs, which stubs were called and how often), so that a bug introduced into `{src}` would make a test fail.

Reply with the whole file in a single ```c code block and nothing else."""

LAST = "Reply with the whole file in a single ```c code block and nothing else."
GOAL4 = "4. It checks behaviour precisely (return values, counters, state changes, event IDs, which stubs were called and how often), so that a bug introduced into `{src}` would make a test fail.\n"

TASK_INTERFACE = """Write the complete contents of `{test}`, the unit test file for `{src}`.

The function bodies of `{src}` are not shown. Work out what each function has to do from the requirements, the headers and the comments, and test that.

Goals, in order:
1. It compiles and links without warnings.
2. Every test passes against the real, unmodified `{src}`.
3. It exercises every requirement and every case the comments describe, including the error paths.
4. It checks behaviour precisely (return values, counters, state changes, event IDs, which stubs were called and how often), so that a bug in `{src}` would make a test fail.

""" + LAST

TASK_DEFECT = """Write the complete contents of `{test}`, the unit test file for `{src}`.

`{src}` may contain defects. Work out what each function is supposed to do from the requirements, the headers and the comments, and write checks for that intended behaviour.

Goals, in order:
1. It compiles and links without warnings.
2. It executes every line and takes every branch of `{src}`.
3. It checks behaviour precisely (return values, counters, state changes, event IDs, which stubs were called and how often), so that a defect in `{src}` makes a check fail.
4. Where you believe `{src}` itself is wrong, keep the check for the intended behaviour even though it will fail, and put a comment that starts with `SUSPECTED DEFECT:` directly above it saying what is wrong. Do not weaken a check to match code you believe is wrong, and do not flag code you believe is right.

""" + LAST


def task_text(variant, src, test):
    assert TASK.endswith(LAST) and GOAL4 in TASK
    text = {"full": TASK, "coverage": TASK.replace(GOAL4, ""), "interface": TASK_INTERFACE, "defect": TASK_DEFECT}[variant]
    return text.format(src=src, test=test)


def strip_license(text):
    return re.sub(r"\A\s*/\*.*?Licensed under.*?\*/\s*", "", text, count=1, flags=re.S)


def read(rel):
    return strip_license(open(os.path.join(CFS, rel), errors="replace").read())


def names(app, unit):
    """(path of the file under test, file name of its test file)"""
    if app == "osal":
        layer, name = unit.split("-", 1)
        return f"osal/src/os/{layer}/src/{'osapi' if layer == 'shared' else 'os-impl'}-{name}.c", f"coveragetest-{name}.c"
    return f"apps/{app}/fsw/src/{unit}.c", f"{unit}_tests.c"


def _skip(text, i):
    """The end of the comment or literal that starts at i, or i itself where neither starts."""
    two = text[i:i + 2]
    if two == "/*":
        j = text.find("*/", i + 2)
        return len(text) if j < 0 else j + 2
    if two == "//":
        j = text.find("\n", i)
        return len(text) if j < 0 else j
    if text[i] in "\"'":
        j = i + 1
        while j < len(text) and text[j] != text[i]:
            j += 2 if text[j] == "\\" else 1
        return j + 1
    return i


def outline(text):
    """A C source file with every function body taken out: declarations, signatures and comments stay."""
    out, i, depth, last = [], 0, 0, ""  # last: the last character of code copied, blanks and comments aside
    while i < len(text):
        j = _skip(text, i)  # comments and literals are copied whole, so a brace inside one is not counted
        if j == i:
            j = i + 1
            if text[i] == "{" and depth == 0 and last == ")":  # the opening brace of a function body: go to its closing brace
                d = 1
                while j < len(text) and d:
                    k = _skip(text, j)
                    if k == j:
                        d += {"{": 1, "}": -1}.get(text[j], 0)
                        k = j + 1
                    j = k
                out.append("{\n    /* body not shown */\n}")
                i, last = j, "}"
                continue
            depth += {"{": 1, "}": -1}.get(text[i], 0)
            last = last if text[i].isspace() else text[i]
        out.append(text[i:j])
        i = j
    return "".join(out)


def requirements(app):
    """The app's functional requirements, as one prompt section ("" where there is no such document, as for OSAL)."""
    rel = f"apps/{app}/docs/{app}_FunctionalRequirements.csv"
    if not os.path.exists(os.path.join(CFS, rel)):
        return ""
    return f"\n--- {rel} (the app's functional requirements) ---\n{read(rel)}"


def under_test(src_rel, variant, source_text):
    """The prompt section for the file under test: whole, or as an outline for the interface variant."""
    text = strip_license(source_text) if source_text is not None else read(src_rel)
    if variant == "interface":
        return f"\n--- {src_rel} (THE FILE UNDER TEST; its function bodies are not shown) ---\n{outline(text)}"
    return f"\n--- {src_rel} (THE FILE UNDER TEST) ---\n{text}"


def build_osal_prompt(unit, variant="full", source_text=None):
    """The file under test, every header it reaches, the test helpers and stub handlers, and NASA's test for a different file."""
    layer, name = unit.split("-", 1)
    src_rel, test_name = names("osal", unit)
    O, COV = "osal/src/os", "osal/src/unit-test-coverage"
    dirs = [f"{O}/inc", f"{O}/shared/inc", f"{O}/{layer}/inc", f"{COV}/ut-stubs/inc"]
    seen, todo = [], [src_rel]
    while todo:  # follow #include lines from the source file
        text = open(os.path.join(CFS, todo.pop()), errors="replace").read()
        for kind, inc in re.findall(r'#include\s+(["<])([\w./-]+)[">]', text):
            cands = [f"{d}/{inc}" for d in dirs] if kind == '"' else [f"{COV}/ut-stubs/inc/OCS_{os.path.basename(inc)}"] * (layer != "shared")
            for rel in cands:
                if os.path.exists(os.path.join(CFS, rel)) and rel not in seen:
                    seen.append(rel); todo.append(rel)
    parts = [OSAL_GUIDE, f"\nThe file under test is in OSAL's `{layer}` layer. Headers it uses:\n"]
    for rel in sorted(seen):
        parts.append(f"\n--- {rel} ---\n{read(rel)}")
    helpers = [f"{COV}/{layer}/src/os-{layer}-coveragetest.h"] + sorted(glob.glob(f"{CFS}/{COV}/ut-stubs/src/*handlers*.c"))
    if layer == "shared":
        helpers.insert(1, f"{COV}/shared/src/os-shared-coverage-support.c")
    else:  # adaptors give a test access to the static data and functions of the file under test
        helpers[1:1] = [f"{COV}/{layer}/adaptors/inc/ut-adaptor-{name}.h", f"{COV}/{layer}/adaptors/src/ut-adaptor-{name}.c"]
    for h in helpers:
        rel = os.path.relpath(h, CFS) if os.path.isabs(h) else h
        parts.append(f"\n--- {rel} (test support you can use) ---\n{read(rel)}")
    ex = f"{COV}/{layer}/src/coveragetest-mutex.c"
    parts.append(f"\n--- {ex} (NASA's test file for a DIFFERENT source file, the {layer} layer's mutex code, only as a style example) ---\n{read(ex)}")
    parts.append(under_test(src_rel, variant, source_text))
    parts.append("\n\n" + task_text(variant, os.path.basename(src_rel), test_name))
    return "".join(parts)


def build_prompt(app, unit, variant="full", source_text=None):
    """`source_text` replaces the present source of the file under test (an older or a faulty version of it)."""
    if app == "osal":
        return build_osal_prompt(unit, variant, source_text)
    parts = [GUIDE, f"\nThe app is `{app}`. Its headers:\n"]
    headers = sorted(glob.glob(f"{CFS}/apps/{app}/fsw/**/*.h", recursive=True) + glob.glob(f"{CFS}/apps/{app}/config/*.h"))
    for h in headers:
        rel = os.path.relpath(h, CFS)
        parts.append(f"\n--- {rel} ---\n{read(rel)}")
    for f in sorted(glob.glob(f"{CFS}/apps/{app}/unit-test/utilities/*")):
        rel = os.path.relpath(f, CFS)
        parts.append(f"\n--- {rel} (test helpers you can use) ---\n{read(rel)}")
    if app in EXAMPLE:
        ex = EXAMPLE[app] if EXAMPLE[app] != unit else ALT_EXAMPLE[app]
        parts.append(f"\n--- apps/{app}/unit-test/{ex}_tests.c (an existing test file for another source file in this app, as a style example) ---\n{read(f'apps/{app}/unit-test/{ex}_tests.c')}")
    else:  # no test file from this app is shown
        parts.append("\n--- apps/hk/unit-test/hk_cmds_tests.c (a test file from a DIFFERENT app, hk, only as a style example; "
                     f"HK_Test_Setup and the other HK_ names are hk's own, use the `{app}` helpers shown above instead) ---\n{read('apps/hk/unit-test/hk_cmds_tests.c')}")
    if variant in ("interface", "defect"):  # what the code should do, from somewhere other than the code
        parts.append(requirements(app))
    parts.append(under_test(f"apps/{app}/fsw/src/{unit}.c", variant, source_text))
    parts.append("\n\n" + task_text(variant, f"{unit}.c", f"{unit}_tests.c"))
    return "".join(parts)


def extract(reply):
    blocks = re.findall(r"```(?:c|C|cpp)?[ \t]*\n(.*?)```", reply, re.S)
    if blocks:
        return max(blocks, key=len)
    m = re.search(r"```(?:c|C)?[ \t]*\n(.*)", reply, re.S)  # unterminated block
    return m[1] if m else ""


def inbench(path):
    """A path under bench/ as the build container sees it."""
    return "/bench/" + os.path.relpath(path, BENCH)


def keep(path, text):
    """Writes text for the build container to read, at a name that carries a hash of the text, and returns that path.

    A file the container reads must never be rewritten with other content under the same name: Docker's file sharing
    on macOS can go on showing the container the old length for a while, which cuts the new content short.
    """
    data = text.encode() if isinstance(text, str) else text
    stem, ext = os.path.splitext(path)
    path = f"{stem}.{hashlib.sha1(data).hexdigest()[:10]}{ext}"
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path + ".part", "wb").write(data)
        os.replace(path + ".part", path)  # whole or not at all: the name promises the content
    return path


def run_scorer(app, unit, cand, out_path, extra=(), timeout=3600):
    """Runs scorer.py in the build container. `cand` is a test file under bench/, or "nasa" for NASA's own.

    A file lock keeps runs from sharing one build tree at the same time; a second tree (CFS_WORK_VOLUME) has its own lock.
    Files named in `extra` are read inside the container: see keep() for the one rule about them. The test file is
    handed over as a copy made with keep(), so it may be written again under its own name between runs.
    """
    vol = os.environ.get("CFS_WORK_VOLUME", "cfs-work")
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    # The container writes to a name that has never existed and the result is moved into place afterwards: a scorer that
    # dies leaves no earlier result to be read as this one, and no file is created again under a name the host removed.
    stamp = f"{os.getpid()}-{time.time_ns()}"
    fresh = f"{out_path}.{stamp}.part"
    if cand != "nasa":
        cand = inbench(keep(os.path.join(BENCH, ".cache", "tests", "test.c"), open(cand, "rb").read()))
    failed = lambda why: {"built": False, "build_errors": "scorer failed: " + why[-1500:], "scorer_failed": True}
    with open(os.path.join(BENCH, ".lock" if vol == "cfs-work" else f".lock-{vol}"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        cmd = ["docker", "run", "--rm", "--name", f"cfs-scorer-{stamp}", "-v", f"{CFS}:/src:ro", "-v", f"{BENCH}:/bench", "-v", f"{vol}:/work", IMAGE,
               "python3", "/bench/scorer.py", app, unit, cand, inbench(fresh), *extra]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            # the timeout stops only the docker client: stop the container too, before the lock on its build tree is given up
            subprocess.run(["docker", "kill", f"cfs-scorer-{stamp}"], capture_output=True)
            return failed(f"no result within {timeout} seconds")
    # the scorer writes its file even when it stops on an error, so the file alone does not show that it finished
    if p.returncode or not os.path.exists(fresh):
        if os.path.exists(fresh):
            os.remove(fresh)
        return failed(p.stdout + p.stderr)
    os.replace(fresh, out_path)
    return json.load(open(out_path))


def fault_options(unit, faults="mutants"):
    """Scorer options for the planted faults (from bench/<faults>/) and, where there are any, the real bugs of one file."""
    extra = ["--mutants", f"/bench/{faults}/{unit}.json"]
    if os.path.exists(os.path.join(BENCH, "realbugs", f"{unit}.json")):
        extra += ["--real-bugs", f"/bench/realbugs/{unit}.json"]
    return extra


def score(app, unit, test_path, out_path, faults="mutants"):
    """The full scoring of one test file: build, run, coverage, planted faults, real bugs."""
    return run_scorer(app, unit, test_path, out_path, fault_options(unit, faults))


def scored(mutants):
    """Positions of the planted faults that count: not the unstable ones, and not the ones no test could detect."""
    return [i for i, m in enumerate(mutants) if not m.get("unstable") and not m.get("equivalent")]


def faulty_source(app, unit, bug_id):
    """The source file with one real bug put back. Made in the container, with the scorer's own patching, and kept in .cache/."""
    d = os.path.join(BENCH, ".cache", "faulty", unit)
    path = os.path.join(d, f"{bug_id}.c")
    if not os.path.exists(path):
        os.makedirs(d, exist_ok=True)
        r = run_scorer(app, unit, "nasa", os.path.join(d, "made.json"), ["--real-bugs", f"/bench/realbugs/{unit}.json", "--write-faulty", inbench(d)])
        if not os.path.exists(path):
            raise SystemExit(f"could not put {bug_id} back into {unit}: {json.dumps(r)[:400]}")
    return path


def defect_outcome(code, s):
    """What a test file written against a faulty source shows, from its runs against the faulty and the fixed source.

    found: checks that fail on the faulty source and pass on the fixed one. enshrined: the opposite, checks that hold
    the bug to be correct. false_alarms: checks that fail on both. found_flagged: found checks the model had marked
    with a SUSPECTED DEFECT comment (within 15 lines above the check).
    """
    faulty, fixed = s.get("run") or {}, (s.get("versions") or [{}])[0]
    if not s.get("built") or not faulty.get("summary") or fixed.get("status") not in ("ok", "check"):
        return {"comparable": False, "status_faulty": "no_build" if not s.get("built") else "timeout" if faulty.get("timeout") else "crash" if not faulty.get("summary") else "ran",
                "status_fixed": fixed.get("status")}
    a, b = set(faulty.get("fail_ids") or []), set(fixed.get("fail_ids") or [])
    lines = code.split("\n")
    marks = [i + 1 for i, l in enumerate(lines) if "SUSPECTED DEFECT" in l]
    flagged = lambda cid: any(0 <= int(cid.rsplit(":", 1)[1]) - m <= 15 for m in marks)
    found = sorted(a - b)
    return {"comparable": True, "found": found, "enshrined": sorted(b - a), "false_alarms": sorted(a & b), "suspected": len(marks),
            "found_flagged": sum(flagged(c) for c in found)}


def feedback(s, app, unit, variant="full"):
    src, test = (os.path.basename(n) for n in names(app, unit))
    again = f"Reply with the complete corrected `{test}` in a single ```c code block."
    if not s.get("built"):
        return f"That file did not build. Compiler and linker errors:\n\n{s.get('build_errors', '')[:7000]}\n\n{again}"
    r = s["run"]
    if r.get("timeout"):
        what = "The test program did not finish within 60 seconds (possibly an endless loop)."
    elif not r.get("summary"):
        what = f"The test program crashed before finishing (exit code {r.get('rc')}). Last output:\n{r.get('tail', '')[-1200:]}"
    elif variant == "defect":  # the model is not told which side is wrong: deciding that is what is being measured
        return (f"That file built. {r['failed']} of {r['total']} checks failed against `{src}`:\n\n{r['fail_lines'][:4000]}\n\n"
                f"For each one, decide whether the test or `{src}` is wrong. Correct the checks where the test is wrong. Keep the checks where you believe "
                f"`{src}` is wrong, each under its `SUSPECTED DEFECT:` comment. Reply with the complete `{test}` in a single ```c code block.")
    else:
        what = f"{r['failed']} of {r['total']} checks failed against the real `{src}`:\n\n{r['fail_lines'][:4000]}"
    verdict = "Fix the tests." if variant == "defect" else "The source file is correct; fix the tests."
    return f"That file built, but: {what}\n\n{verdict} {again}"


# ---------- local models through LM Studio ----------
def sh(*a):
    return subprocess.run(a, capture_output=True, text=True).stdout


def memory():
    vm = sh("vm_stat")
    page = int(re.search(r"page size of (\d+)", vm).group(1))
    wired = int(re.search(r"Pages wired down:\s+(\d+)", vm).group(1)) * page / 2**30
    free = int(re.search(r"free percentage: (\d+)", sh("memory_pressure")).group(1))
    swap = float(re.search(r"used = ([\d.]+)M", sh("sysctl", "vm.swapusage")).group(1))
    return {"wired_gib": round(wired, 1), "free_pct": free, "swap_mb": swap}


def local_chat(model, messages):
    # LOCAL_SAMPLING, e.g. '{"temperature": 1.0, "top_k": 64, "top_p": 0.95}', replaces the default greedy decoding
    body = {"model": model, "messages": messages, "max_tokens": MAX_TOKENS, "stream": True, "stream_options": {"include_usage": True},
            **json.loads(os.environ.get("LOCAL_SAMPLING") or '{"temperature": 0}')}
    req = urllib.request.Request(URL, json.dumps(body).encode(), {"Content-Type": "application/json"})
    start = time.time(); first = last = usage = finish = None; text = ""; think = 0; thoughts = []
    with urllib.request.urlopen(req, timeout=TIME_CAP + 60) as resp:
        for line in resp:
            if time.time() - start > TIME_CAP:
                finish = "time_cap"; break
            if line.startswith(b"data: {"):
                d = json.loads(line[6:]); usage = d.get("usage") or usage
                for c in d.get("choices") or []:
                    delta = c.get("delta") or {}
                    t = delta.get("content") or ""; r = delta.get("reasoning_content") or delta.get("reasoning") or ""
                    if t or r:
                        last = time.time(); first = first or last
                    text += t; think += len(r); thoughts.append(r); finish = c.get("finish_reason") or finish
    u = usage or {}
    return {"text": text, "history": text, "thoughts": "".join(thoughts), "seconds": round(time.time() - start, 1), "first_s": first and round(first - start, 1),
            "input_tokens": u.get("prompt_tokens"), "output_tokens": u.get("completion_tokens"), "finish": finish, "reasoning_chars": think}


# ---------- Claude through the Anthropic SDK ----------
PRICE = {"claude-opus-5-5": (4.0, 20.0, 0.20), "claude-sonnet-5-5": (2.0, 10.0, 0.10)}  # $ per million: input, output, cache read
_client = None
_max_out = {}


def claude_chat(model, messages):
    global _client
    if _client is None:
        import anthropic
        key = os.environ.get("ANTHROPIC_API_KEY") or subprocess.run(["security", "find-generic-password", "-s", "anthropic-api-key", "-w"], capture_output=True, text=True).stdout.strip()
        if not key:
            raise SystemExit("no Anthropic API key found")
        _client = anthropic.Anthropic(api_key=key)
    if model not in _max_out:  # the largest reply the model allows, so a long test file is never cut off by our own setting
        try:
            _max_out[model] = int(_client.models.retrieve(model).max_tokens)
        except Exception:
            _max_out[model] = 64000
    start = time.time(); first = None
    # No refusal fallback on purpose: a benchmark answer must come from the model being measured.
    with _client.messages.stream(model=model, max_tokens=_max_out[model], thinking={"type": "adaptive"}, output_config={"effort": "high"},
                                 cache_control={"type": "ephemeral"},  # a repair round re-reads the same long prompt at the cache price
                                 messages=messages) as stream:
        for event in stream:
            if first is None and event.type == "content_block_start":
                first = time.time()
        msg = stream.get_final_message()
    text = "".join(b.text for b in msg.content if b.type == "text")
    u = msg.usage
    cin, cout, cread = PRICE.get(model, (0, 0, 0))
    wrote, cached = getattr(u, "cache_creation_input_tokens", 0) or 0, getattr(u, "cache_read_input_tokens", 0) or 0
    return {"text": text, "history": msg.content, "seconds": round(time.time() - start, 1), "first_s": first and round(first - start, 1),
            "input_tokens": u.input_tokens + wrote + cached, "cached_tokens": cached, "output_tokens": u.output_tokens, "finish": msg.stop_reason,
            "cost_usd": round((u.input_tokens * cin + wrote * cin * 1.25 + cached * cread + u.output_tokens * cout) / 1e6, 4)}


def result_dir(tag, unit, bug=None, subdir=None, **_):
    """Where one run is kept: results/<tag>/[<subdir>/]<unit>, or <unit>@<bug> for a defect run."""
    return os.path.join(BENCH, "results", tag, subdir or "", f"{unit}@{bug}" if bug else unit)


def finished(d, variant):
    """The record of a run that is already in d, or None. A tag holds one variant of a file, so asking for another is an error."""
    done = os.path.join(d, "run.json")
    if not os.path.exists(done):
        return None
    r = json.load(open(done))
    if r.get("variant", "full") != variant:
        raise SystemExit(f"{os.path.relpath(d, BENCH)} already holds a {r.get('variant', 'full')} run; use another tag for the {variant} variant")
    return r


def run_target(chat, model, tag, app, unit, variant="full", bug=None, source=None, versions=None, subdir=None):
    """One file for one model: prompt, reply, scoring, and repair rounds while the file does not pass.

    bug: a real bug's id; the model is shown the source with that bug put back (the defect runs).
    source, versions: another version of the file under test to write the tests against (a path under bench/), and the
    versions to run the finished tests against afterwards, as [{"id": ..., "path": ...}] (the replay runs).
    subdir: a directory under the tag to keep the run in, so that it is not taken for an ordinary run of the same file.
    """
    variant = "defect" if bug else variant
    d = result_dir(tag, unit, bug, subdir)
    done = os.path.join(d, "run.json")
    record = finished(d, variant)
    if record:
        return record
    os.makedirs(d, exist_ok=True)
    if bug:
        source, versions = faulty_source(app, unit, bug), [{"id": "fixed", "path": "present"}]
    prompt = build_prompt(app, unit, variant, open(source, errors="replace").read() if source else None)
    messages = [{"role": "user", "content": prompt}]
    record = {"model": model, "app": app, "unit": unit, "variant": variant, "bug": bug, "prompt_chars": len(prompt), "attempts": []}
    if source:
        vfile = keep(os.path.join(d, "versions.json"), json.dumps(versions or []))
        record["source"] = os.path.relpath(source, BENCH)
    reviewed = False  # defect runs: the model has been shown its failing checks once and has answered
    for n in range(1 + REPAIRS):
        try:
            r = chat(model, messages)
        except Exception as e:
            if "credit balance" in repr(e) or "authentication" in repr(e).lower():
                # an account problem, not a model result: stop the whole run and write nothing, so the file is retried next time
                raise SystemExit(f"{tag} {unit} stopped: {repr(e)[:300]}")
            record["attempts"].append({"error": repr(e)[:500]}); break
        code = extract(r["text"])
        test_path = os.path.join(d, f"attempt{n + 1}.c")
        open(test_path, "w").write(code)
        out_path = os.path.join(d, f"attempt{n + 1}.json")
        if not code.strip():
            s = {"built": False, "build_errors": "The reply contained no C code block.", "no_code": True}
        elif source:  # scored against that version, then run against the others; planted faults belong to the present source
            s = run_scorer(app, unit, test_path, out_path, ["--source", inbench(source), "--versions", inbench(vfile)])
        else:
            s = score(app, unit, test_path, out_path)
        if r.get("thoughts"):  # kept so a reply that never reaches code can be inspected afterwards
            open(os.path.join(d, f"attempt{n + 1}.think.txt"), "w").write(r["thoughts"])
        a = {k: v for k, v in r.items() if k not in ("text", "history", "thoughts")}
        a["sampling"] = os.environ.get("LOCAL_SAMPLING") if chat is local_chat else None
        run = s.get("run") or {}
        a.update({"test_lines": code.count("\n"), "built": bool(s.get("built")), "passes": bool(s.get("passes")), "flaky": bool(s.get("flaky")),
                  "checks": run.get("total"), "failed": run.get("failed"),
                  "coverage": s.get("coverage"), "mutants": s.get("mutants"), "mutant_reasons": s.get("mutant_reasons"), "real_bugs": s.get("real_bugs"),
                  "no_code": bool(s.get("no_code")), "scorer_failed": bool(s.get("scorer_failed"))})
        if source:
            a["versions"] = [{k: v.get(k) for k in ("id", "status", "total", "failed", "fail_ids")} for v in s.get("versions") or []]
        if bug:
            a["defect"] = defect_outcome(code, s)
        record["attempts"].append(a)
        print(tag, os.path.basename(d), f"attempt {n + 1}", {k: a[k] for k in ("seconds", "output_tokens", "finish", "built", "passes", "checks", "failed", "coverage")},
              "bugs", a["mutants"] and f"{a['mutants'].count('killed')}/{len(a['mutants'])}", "real", a["real_bugs"], "defect", a.get("defect"), flush=True)
        if a["passes"] or r.get("finish") in ("time_cap", "refusal") or a["scorer_failed"]:
            break
        if bug and run.get("summary"):  # failing checks may be the point here: one round to review them, then the file stands
            if reviewed:
                break
            reviewed = True
        messages += [{"role": "assistant", "content": r["history"] or "(no reply)"}, {"role": "user", "content": feedback(s, app, unit, variant)}]
    json.dump(record, open(done, "w"), indent=1)
    return record


def bug_targets():
    """(app, unit, bug id) for every real bug: the defect runs take them one at a time."""
    return [(d["app"], d["unit"], b["id"]) for d in _REAL for b in d["bugs"]]


def arguments(args, flags=()):
    """Splits a command line into its --set and --variant values, the bare flags present, and the unit names."""
    opts, units, i = {"set": None, "variant": "full"}, [], 0
    while i < len(args):
        if args[i] in ("--set", "--variant"):
            if i + 1 >= len(args):
                raise SystemExit(f"{args[i]} needs a value")
            opts[args[i][2:]] = args[i + 1]; i += 2
        elif args[i] in flags:
            opts[args[i][2:]] = True; i += 1
        elif args[i].startswith("--"):
            raise SystemExit(f"unknown option {args[i]}")
        else:
            units.append(args[i]); i += 1
    if opts["set"] not in (None, "real", "osal", "defect") or opts["variant"] not in VARIANTS[:3]:
        raise SystemExit("--set is real, osal or defect; --variant is coverage or interface")
    return opts, units


def jobs(opts, units):
    """The runs a command line asks for, as keyword arguments for run_target."""
    if opts["set"] == "defect":
        if opts["variant"] != "full":
            raise SystemExit("--set defect has its own prompt; it cannot be combined with --variant")
        return [dict(app=a, unit=u, bug=b) for a, u, b in bug_targets() if not units or u in units or b in units]
    pool = {None: TARGETS, "real": REAL_TARGETS, "osal": OSAL_TARGETS}[opts["set"]]
    return [dict(app=a, unit=u, variant=opts["variant"]) for a, u in pool if not units or u in units]


def drive(kind, model, tag, todo):
    """Runs a list of jobs (keyword arguments for run_target) with a Claude model or a local one."""
    if kind == "claude":
        for job in todo:
            run_target(claude_chat, model, tag, **job)
        return
    if os.environ.get("LOCAL_URL"):  # a server someone else manages: no loading, no memory watch
        for job in todo:
            run_target(local_chat, model, tag, **job)
        return
    if "No models are currently loaded" not in str(subprocess.run([LMS, "ps"], capture_output=True, text=True)):
        raise SystemExit("another model is loaded; not starting")
    before = memory(); stop = threading.Event(); aborted = []

    def watch():  # safety stop: unload if memory gets tight or swap grows
        while not stop.is_set():
            m = memory()
            # free memory is the real limit; a big model pushes other apps' idle pages to swap, so allow 4 GB of swap growth
            if m["free_pct"] < 10 or m["swap_mb"] > before["swap_mb"] + 4096:
                aborted.append(m); subprocess.run([LMS, "unload", "--all"], capture_output=True, timeout=120); return
            stop.wait(2)
    w = threading.Thread(target=watch); w.start()
    try:
        p = subprocess.run([LMS, "load", model, "-c", str(CONTEXT), "--parallel", "1", "-y"], capture_output=True, text=True, timeout=900)
        if p.returncode:
            raise SystemExit("load failed: " + (p.stdout + p.stderr)[-800:])
        for job in todo:
            if aborted:
                print(tag, "stopped by memory safety check", aborted[0], flush=True); break
            run_target(local_chat, model, tag, **job)
            if aborted:  # the model was unloaded part-way through this file, so its result is not a real score
                d = result_dir(tag, **job)
                os.makedirs(os.path.join(BENCH, "results", "_aborted"), exist_ok=True)
                os.rename(d, os.path.join(BENCH, "results", "_aborted", f"{tag}_{os.path.basename(d)}_{int(time.time())}"))
    finally:
        stop.set(); w.join()
        subprocess.run([LMS, "unload", "--all"], capture_output=True, timeout=120)


def main():
    if len(sys.argv) < 4 or sys.argv[1] not in ("local", "claude"):
        raise SystemExit(__doc__)
    kind, model, tag = sys.argv[1:4]
    drive(kind, model, tag, jobs(*arguments(sys.argv[4:])))


if __name__ == "__main__":
    main()
