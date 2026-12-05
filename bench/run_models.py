"""Asks a model to write cFS unit tests, scores them in the build container, and allows repair rounds.

usage: run_models.py local  <lmstudio-model-key> <tag> [--set real|osal] [unit ...]
       run_models.py claude <claude-model-id>    <tag> [--set real|osal] [unit ...]

The default set is ten hk/md files scored with planted bugs. `--set real` is the files in realbugs/, which are also scored
against real bugs from cFS history; there the style example comes from a different app, so the model never sees a NASA
test file from the app it is writing tests for. `--set osal` is the OSAL files with real bugs (realbugs/shared-*.json and
vxworks-*.json); there the example is NASA's test for a different OSAL file.
"""
import fcntl, glob, json, os, re, subprocess, sys, threading, time, urllib.request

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


def build_osal_prompt(unit):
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
    parts.append(f"\n--- {src_rel} (THE FILE UNDER TEST) ---\n{read(src_rel)}")
    parts.append("\n\n" + TASK.format(src=os.path.basename(src_rel), test=test_name))
    return "".join(parts)


def build_prompt(app, unit):
    if app == "osal":
        return build_osal_prompt(unit)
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
    parts.append(f"\n--- apps/{app}/fsw/src/{unit}.c (THE FILE UNDER TEST) ---\n{read(f'apps/{app}/fsw/src/{unit}.c')}")
    parts.append("\n\n" + TASK.format(src=f"{unit}.c", test=f"{unit}_tests.c"))
    return "".join(parts)


def extract(reply):
    blocks = re.findall(r"```(?:c|C|cpp)?[ \t]*\n(.*?)```", reply, re.S)
    if blocks:
        return max(blocks, key=len)
    m = re.search(r"```(?:c|C)?[ \t]*\n(.*)", reply, re.S)  # unterminated block
    return m[1] if m else ""


def score(app, unit, test_path, out_path):
    """Runs the scorer in the container. A file lock keeps runs from sharing the build tree at the same time."""
    rel = lambda p: "/bench/" + os.path.relpath(p, BENCH)
    with open(os.path.join(BENCH, ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        cmd = ["docker", "run", "--rm", "-v", f"{CFS}:/src:ro", "-v", f"{BENCH}:/bench", "-v", "cfs-work:/work", IMAGE,
               "python3", "/bench/scorer.py", app, unit, rel(test_path), rel(out_path), "--mutants", f"/bench/mutants/{unit}.json"]
        cmd[cmd.index("cfs-work:/work")] = os.environ.get("CFS_WORK_VOLUME", "cfs-work") + ":/work"  # a private build copy can be named here
        if os.path.exists(os.path.join(BENCH, "realbugs", f"{unit}.json")):
            cmd += ["--real-bugs", f"/bench/realbugs/{unit}.json"]
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
    if not os.path.exists(out_path):
        return {"built": False, "build_errors": "scorer failed: " + (p.stdout + p.stderr)[-1500:], "scorer_failed": True}
    return json.load(open(out_path))


def feedback(s, app, unit):
    src, test = (os.path.basename(n) for n in names(app, unit))
    if not s.get("built"):
        return f"That file did not build. Compiler and linker errors:\n\n{s.get('build_errors', '')[:7000]}\n\nReply with the complete corrected `{test}` in a single ```c code block."
    r = s["run"]
    if r.get("timeout"):
        what = "The test program did not finish within 60 seconds (possibly an endless loop)."
    elif not r.get("summary"):
        what = f"The test program crashed before finishing (exit code {r.get('rc')}). Last output:\n{r.get('tail', '')[-1200:]}"
    else:
        what = f"{r['failed']} of {r['total']} checks failed against the real `{src}`:\n\n{r['fail_lines'][:4000]}"
    return f"That file built, but: {what}\n\nThe source file is correct; fix the tests. Reply with the complete corrected `{test}` in a single ```c code block."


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


def run_target(chat, model, tag, app, unit):
    d = os.path.join(BENCH, "results", tag, unit)
    os.makedirs(d, exist_ok=True)
    done = os.path.join(d, "run.json")
    if os.path.exists(done):
        return json.load(open(done))
    prompt = build_prompt(app, unit)
    messages = [{"role": "user", "content": prompt}]
    record = {"model": model, "app": app, "unit": unit, "prompt_chars": len(prompt), "attempts": []}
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
        if code.strip():
            s = score(app, unit, test_path, os.path.join(d, f"attempt{n + 1}.json"))
        else:
            s = {"built": False, "build_errors": "The reply contained no C code block.", "no_code": True}
        if r.get("thoughts"):  # kept so a reply that never reaches code can be inspected afterwards
            open(os.path.join(d, f"attempt{n + 1}.think.txt"), "w").write(r["thoughts"])
        a = {k: v for k, v in r.items() if k not in ("text", "history", "thoughts")}
        a["sampling"] = os.environ.get("LOCAL_SAMPLING") if chat is local_chat else None
        a.update({"test_lines": code.count("\n"), "built": bool(s.get("built")), "passes": bool(s.get("passes")),
                  "checks": (s.get("run") or {}).get("total"), "failed": (s.get("run") or {}).get("failed"),
                  "coverage": s.get("coverage"), "mutants": s.get("mutants"), "real_bugs": s.get("real_bugs"), "no_code": bool(s.get("no_code")), "scorer_failed": bool(s.get("scorer_failed"))})
        record["attempts"].append(a)
        print(tag, unit, f"attempt {n + 1}", {k: a[k] for k in ("seconds", "output_tokens", "finish", "built", "passes", "checks", "failed", "coverage")},
              "bugs", a["mutants"] and f"{a['mutants'].count('killed')}/{len(a['mutants'])}", "real", a["real_bugs"], flush=True)
        if a["passes"] or r.get("finish") in ("time_cap", "refusal") or a["scorer_failed"]:
            break
        messages += [{"role": "assistant", "content": r["history"] or "(no reply)"}, {"role": "user", "content": feedback(s, app, unit)}]
    json.dump(record, open(done, "w"), indent=1)
    return record


def main():
    kind, model, tag = sys.argv[1:4]
    units = sys.argv[4:]
    pool = TARGETS
    if units[:1] == ["--set"]:
        pool, units = {"real": REAL_TARGETS, "osal": OSAL_TARGETS}[units[1]], units[2:]
    targets = [t for t in pool if not units or t[1] in units]
    if kind == "claude":
        for app, unit in targets:
            run_target(claude_chat, model, tag, app, unit)
        return
    if os.environ.get("LOCAL_URL"):  # a server someone else manages: no loading, no memory watch
        for app, unit in targets:
            run_target(local_chat, model, tag, app, unit)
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
        for app, unit in targets:
            if aborted:
                print(tag, "stopped by memory safety check", aborted[0], flush=True); break
            run_target(local_chat, model, tag, app, unit)
            if aborted:  # the model was unloaded part-way through this file, so its result is not a real score
                os.makedirs(os.path.join(BENCH, "results", "_aborted"), exist_ok=True)
                os.rename(os.path.join(BENCH, "results", tag, unit), os.path.join(BENCH, "results", "_aborted", f"{tag}_{unit}_{int(time.time())}"))
    finally:
        stop.set(); w.join()
        subprocess.run([LMS, "unload", "--all"], capture_output=True, timeout=120)


if __name__ == "__main__":
    main()
