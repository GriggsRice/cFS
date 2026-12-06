"""Runs inside the build container. Scores one unit-test file for one cFS source file.

usage: scorer.py <app|osal> <unit> <test_file|nasa> <out.json> [options]

  --mutants F          run the planted faults listed in F (only for a test file that passes)
  --gen-mutants N|all  make planted faults from the source (N of them, or every one the operators give), record
                       NASA's verdict on each and write them to the --mutants file. Each fault is run twice; one
                       whose verdict changes is marked "unstable".
  --qualify            mark the faults in the --mutants file that cannot be scored fairly: "equivalent" (the
                       compiler produces the same code, so no test can tell) and "unstable" (the fault makes the
                       source read an uninitialized variable). The test file is not used.
  --real-bugs F        put each real bug in F back and see whether the tests notice (only for a passing test file)
  --write-faulty D     with --real-bugs: write the source with each bug put back to D/<bug id>.c. The test file is not used.
  --source F           use F as the file under test in place of the present source (an older or a faulty version)
  --versions F         after the main run, run the same tests against each version of the source listed in F
  --detail             list the source lines and branches not covered

Scores: does it build, do its tests pass (three runs in a row), line/branch coverage of the target file, and how many
planted bugs (mutants) make the tests fail. Pristine sources are always restored from the read-only /src mount.
"""
import filecmp, json, os, random, re, shutil, subprocess, sys, time

app, unit, cand, out_path = sys.argv[1:5]
opts = sys.argv[5:]
ROOT, PRISTINE = "/work/cFS", "/src"
BUILD = f"{ROOT}/build-native_std/native/default_cpu1"
if app == "osal":  # unit is "<layer>-<name>", e.g. shared-queue or vxworks-timebase
    layer, name = unit.split("-", 1)
    TREE_REL = "osal"
    SRC_REL = f"osal/src/os/{layer}/src/{'osapi' if layer == 'shared' else 'os-impl'}-{name}.c"
    TEST_REL = f"osal/src/unit-test-coverage/{layer}/src/coveragetest-{name}.c"
    TARGET = f"coverage-{layer}-{name}-testrunner"
    RUNNER = f"{BUILD}/osal/unit-test-coverage/{layer}/{TARGET}"
    OBJDIR = f"{BUILD}/osal/unit-test-coverage/{layer}/CMakeFiles/utobj_coverage-{layer}-{name}.dir{ROOT}/osal/src/os/{layer}/src"
else:
    TREE_REL = f"apps/{app}"
    SRC_REL = f"apps/{app}/fsw/src/{unit}.c"
    TEST_REL = f"apps/{app}/unit-test/{unit}_tests.c"
    TARGET = f"coverage-{app}-{unit}-testrunner"
    RUNNER = f"{BUILD}/apps/{app}/unit-test/{TARGET}"
    OBJDIR = f"{BUILD}/apps/{app}/unit-test/CMakeFiles/coverage-{app}-{unit}-object.dir{ROOT}/apps/{app}/fsw/src"
GCDA = os.path.basename(SRC_REL) + ".gcda"
REPEATS = 3  # a test file passes only if it passes this many runs in a row


def opt(name):
    return opts[opts.index(name) + 1] if name in opts else None


def restore(rel):
    shutil.copyfile(f"{PRISTINE}/{rel}", f"{ROOT}/{rel}")


def put_source(path=None):
    """Puts a version of the file under test in the build tree; with no path, the present (pristine) one."""
    shutil.copyfile(path or f"{PRISTINE}/{SRC_REL}", f"{ROOT}/{SRC_REL}")


def build():
    p = subprocess.run(["make", "-C", BUILD, TARGET], capture_output=True, text=True)
    # compiler and linker diagnostics arrive on stderr, with the "in expansion of macro" notes and source excerpts
    errs = [l.replace(ROOT + "/", "") for l in p.stderr.splitlines() if not l.startswith(("make[", "make:"))]
    return p.returncode == 0, "\n".join(errs)[:7000]


def run(timeout=60):
    gcda = f"{OBJDIR}/{GCDA}"
    if os.path.exists(gcda):
        os.remove(gcda)
    t = time.time()
    try:
        p = subprocess.run([RUNNER], capture_output=True, text=True, timeout=timeout, cwd=os.path.dirname(RUNNER), errors="replace")
    except subprocess.TimeoutExpired:
        return {"rc": None, "timeout": True, "total": 0, "passed": 0, "failed": 0, "fail_lines": "", "fail_ids": [], "seconds": timeout}
    m = re.search(r"SUMMARY\s+TOTAL::(\d+)\s+PASS::(\d+)\s+FAIL::(\d+)", p.stdout)
    fails = [l for l in p.stdout.splitlines() if l.startswith("[ FAIL]") or "TSF" in l[:8] or "TTF" in l[:8]]
    # a check is named by where it is in the test file, so the same check can be followed from one source version to the next
    ids = sorted({x[1] for x in (re.match(r"\[\s*(?:FAIL|TSF|TTF)\]\s+\S+\s+(\S+:\d+)\s", l) for l in fails) if x})
    r = {"rc": p.returncode, "timeout": False, "total": int(m[1]) if m else 0, "passed": int(m[2]) if m else 0,
         "failed": int(m[3]) if m else 0, "summary": bool(m), "fail_lines": "\n".join(fails[:25])[:4000], "fail_ids": ids[:400],
         "seconds": round(time.time() - t, 2)}
    if not m:
        r["tail"] = (p.stdout[-800:] + p.stderr[-800:])
    return r


def ok(r):
    return bool(r.get("rc") == 0 and r.get("summary") and r["failed"] == 0 and r["total"] > 0)


def limit_for(clean_seconds):
    """Seconds a run against a fault may take. A fault that makes the code loop forever is detected by this limit, so it is
    kept short; it grows with the clean run, so a slow test file is not counted as detecting every fault by running out of time."""
    return max(5, round(clean_seconds * 20))


def why(r):
    """How a run went: ok, or the way it failed."""
    return "ok" if ok(r) else "timeout" if r.get("timeout") else "check" if r.get("summary") else "crash"


def coverage():
    p = subprocess.run(["gcov", "-b", "-c", GCDA], capture_output=True, text=True, cwd=OBJDIR)
    block = p.stdout.split("File '")
    for b in block:
        if b.startswith(f"{ROOT}/{SRC_REL}'"):
            g = lambda pat: (lambda m: float(m[1]) if m else None)(re.search(pat + r":(\d+\.\d+)% of", b))
            return {"lines": g("Lines executed"), "branches_taken": g("Taken at least once"), "branches_executed": g("Branches executed")}
    return {"lines": None, "branches_taken": None}


def uncovered():
    """Source lines never run and lines with a branch never taken, read from the gcov listing (for --detail)."""
    path = f"{OBJDIR}/{os.path.basename(SRC_REL)}.gcov"
    if not os.path.exists(path):
        return None
    lines, branches, cur = [], [], None
    for row in open(path, errors="replace"):
        m = re.match(r"\s*([^:]+):\s*(\d+):(.*)", row)
        if row.startswith("branch"):
            if cur and ("never executed" in row or re.search(r"taken 0\b", row)) and cur not in branches:
                branches.append(cur)
        elif m and not row.startswith(("call", "function")):
            cur = f"{m[2]}: {m[3].strip()}"
            if m[1].strip() in ("#####", "====="):
                lines.append(cur)
    return {"lines_not_run": lines[:60], "branches_not_taken": [b for b in branches if b not in lines][:60]}


OPS = [("==", "!="), ("!=", "=="), ("<=", "<"), (">=", ">"), (" < ", " <= "), (" > ", " >= "), ("&&", "||"), ("||", "&&"),
       ("true", "false"), ("false", "true"), ("++", "--"), (" + ", " - "), (" - ", " + ")]


def gen_mutants(n):
    """n faults, at most one per line and balanced across kinds; or, with n None, every fault the operators give."""
    lines = open(f"{PRISTINE}/{SRC_REL}").read().split("\n")
    found, depth, in_comment = [], 0, False
    for i, line in enumerate(lines):
        s = line.strip()
        if in_comment:
            in_comment = "*/" not in s
            continue
        if s.startswith("/*"):
            in_comment = "*/" not in s
            continue
        d0 = depth
        depth += line.count("{") - line.count("}")
        if d0 == 0 or not s or s.startswith(("//", "#", "*")) or s in ("{", "}"):
            continue
        code = line.split("//")[0].split("/*")[0]
        for old, new in OPS:
            j = code.find(old)
            if j >= 0 and code[:j].count('"') % 2 == 0:
                found.append({"line": i, "kind": "operator", "old": line, "new": code[:j] + new + code[j + len(old):]})
        if re.match(r"^\s*[A-Za-z_][\w\.\->\[\]\*\s]*=[^=].*;\s*$", code) and "==" not in code and not re.match(r"^\s*(const|static|int|uint|size_t|bool|char|CFE_|OS_|[A-Z]+_\w+_t)\b.*\b\w+\s*=", code):
            found.append({"line": i, "kind": "drop_assignment", "old": line, "new": re.match(r"^\s*", line)[0] + ";"})
        elif re.match(r"^\s*[A-Za-z_]\w*\(.*\);\s*$", code):
            found.append({"line": i, "kind": "drop_call", "old": line, "new": re.match(r"^\s*", line)[0] + ";"})
    if n is None:
        seen = set()
        return [m for m in found if not ((m["line"], m["new"]) in seen or seen.add((m["line"], m["new"])))]
    random.Random(f"{app}/{unit}").shuffle(found)
    picked, per_line = [], set()
    for m in found:  # at most one mutant per line, balanced across kinds
        if m["line"] not in per_line and sum(p["kind"] == m["kind"] for p in picked) < n * 0.5:
            picked.append(m); per_line.add(m["line"])
        if len(picked) >= n:
            break
    return sorted(picked, key=lambda m: m["line"])


def mutation(mutants, clean_seconds=0.0):
    """Verdict for each fault, and for each kill the way the run failed (check, crash or timeout)."""
    src = open(f"{PRISTINE}/{SRC_REL}").read().split("\n")
    limit = limit_for(clean_seconds)
    res, reasons = [], []
    try:
        for m in mutants:
            assert src[m["line"]] == m["old"]
            skip = next((k for k in ("unstable", "equivalent") if m.get(k)), None)  # no repeatable verdict, or no test can tell: not scored
            if skip:
                res.append(skip); reasons.append(None); continue
            open(f"{ROOT}/{SRC_REL}", "w").write("\n".join(src[:m["line"]] + [m["new"]] + src[m["line"] + 1:]))
            built, _ = build()
            put_source()  # the faulty source is compiled in; its text is put back so a test cannot find the fault by reading the file
            if not built:
                res.append("invalid"); reasons.append(None); continue
            w = why(run(limit))
            res.append("survived" if w == "ok" else "killed"); reasons.append(None if w == "ok" else w)
    finally:
        restore(SRC_REL)
        build()
    return res, reasons


def qualify(mutants):
    """Marks faults that cannot be scored fairly, by compiling each one with optimisation and without coverage counters.

    The same object file as the unchanged source means the fault changes nothing a test could see ("equivalent").
    A new uninitialized-variable warning means its outcome depends on what happens to be in memory ("unstable").
    """
    flags = open(OBJDIR.split(".dir/")[0] + ".dir/flags.make").read()
    get = lambda k: re.search(rf"^{k} = (.*)$", flags, re.M)[1].split()
    drop = {"-g", "-pg", "-ftest-coverage", "-fprofile-arcs", "-Werror"}
    cc = ["cc", *get("C_DEFINES"), *get("C_INCLUDES"), *[f for f in get("C_FLAGS") if f not in drop], "-O2", "-Wuninitialized", "-Wmaybe-uninitialized", "-c", f"{ROOT}/{SRC_REL}"]

    def compile_to(out):
        p = subprocess.run(cc + ["-o", out], capture_output=True, text=True)
        return p.returncode == 0, set(re.findall(r"warning: (.*\[-Wmaybe-uninitialized\]|.*\[-Wuninitialized\])", p.stderr))
    src = open(f"{PRISTINE}/{SRC_REL}").read().split("\n")
    try:
        put_source()
        built, base_warn = compile_to("/tmp/base.o")
        assert built, "the unchanged source does not compile with the qualifying flags"
        for m in mutants:
            assert src[m["line"]] == m["old"]
            m.pop("equivalent", None)  # worked out afresh; an "unstable" mark stays, it may rest on a verdict that changed between runs
            open(f"{ROOT}/{SRC_REL}", "w").write("\n".join(src[:m["line"]] + [m["new"]] + src[m["line"] + 1:]))
            built, warn = compile_to("/tmp/mut.o")
            if not built:
                continue
            if filecmp.cmp("/tmp/base.o", "/tmp/mut.o", shallow=False):
                # the same code, yet NASA's tests told the two apart in the unoptimised test build: only undefined behaviour does that
                m["unstable" if m.get("nasa") == "killed" else "equivalent"] = True
            elif warn - base_warn:
                m["unstable"] = True
    finally:
        restore(SRC_REL)
    return {k: sum(bool(m.get(k)) for m in mutants) for k in ("equivalent", "unstable")}


def versions(items):
    """Runs the test file, unchanged, against other versions of the source: which checks fail on each."""
    res = []
    try:
        for v in items:
            put_source(None if v["path"] == "present" else v["path"])
            built, errs = build()
            r = run() if built else {}
            res.append({"id": v["id"], "built": built, "status": why(r) if built else "no_build", "total": r.get("total"), "failed": r.get("failed"),
                        "fail_ids": r.get("fail_ids", []), "evidence": (errs[:600] if not built else (r.get("fail_lines") or r.get("tail") or "")[:1500])})
    finally:
        restore(SRC_REL)
        build()
    return res


def unfix(bug):
    """Takes one real fix out of the source in the build tree again. False if its patch does not apply."""
    tree = f"{ROOT}/{TREE_REL}"
    args = ["--ignore-whitespace", "-C1"] if bug.get("fuzzy") else []
    ap = subprocess.run(["git", "apply", "-R", *args, bug["patch"]], cwd=tree, capture_output=True, text=True)
    if ap.returncode:
        ap = subprocess.run(f"patch -R -p1 --no-backup-if-mismatch -F3 < {bug['patch']}", shell=True, cwd=tree, capture_output=True, text=True)
    return ap.returncode == 0


def write_faulty(bugs, dest):
    """Saves the source with each real bug put back, for runs that show a model the faulty version."""
    os.makedirs(dest, exist_ok=True)
    done = {}
    for bug in bugs:
        rel = f"{TREE_REL}/{bug['file']}"
        try:
            done[bug["id"]] = unfix(bug)
            if done[bug["id"]]:
                shutil.copyfile(f"{ROOT}/{rel}", f"{dest}/{bug['id']}.c")
        finally:
            restore(rel)
    return done


def real_bugs(bugs, clean_seconds=0.0):
    """Puts each real, historical bug back into the source (one at a time) and checks whether the tests notice."""
    res, limit = {}, limit_for(clean_seconds)
    try:
        for bug in bugs:
            if not unfix(bug):
                res[bug["id"]] = "invalid"
            else:
                built, _ = build()
                restore(f"{TREE_REL}/{bug['file']}")  # compiled in; the text goes back, as for planted faults
                r = run(limit) if built else {}
                res[bug["id"]] = "invalid" if not built else ("missed" if ok(r) else "caught")
                if built and not ok(r):  # which checks noticed the bug
                    result.setdefault("real_bug_evidence", {})[bug["id"]] = "timeout" if r.get("timeout") else (r.get("fail_lines") or r.get("tail") or "")[:1500]
            restore(f"{TREE_REL}/{bug['file']}")
    finally:
        restore(SRC_REL)
        build()
    return res


def score():
    put_source(source)
    if cand == "nasa":
        restore(TEST_REL)
    else:
        shutil.copyfile(cand, f"{ROOT}/{TEST_REL}")
    result["built"], result["build_errors"] = build()
    if result["built"]:
        result["run"] = run()
        again = [run() for _ in range(REPEATS - 1)] if ok(result["run"]) else []
        result["flaky"] = any(not ok(r) for r in again)  # passed once, then did not: the tests depend on something that is not fixed
        if result["flaky"]:
            result["run"] = next(r for r in again if not ok(r))
        result["passes"] = ok(result["run"])
        clean_seconds = max([result["run"].get("seconds", 0)] + [r.get("seconds", 0) for r in again])
        result["coverage"] = coverage() if result["run"].get("summary") else {"lines": 0.0, "branches_taken": 0.0}
        if "--detail" in opts and result["run"].get("summary"):
            result["uncovered"] = uncovered()
        if source:  # planted faults and real bugs are defined against the present source, not against another version
            assert not {"--gen-mutants", "--mutants", "--real-bugs"} & set(opts), "--source cannot be combined with planted faults or real bugs"
        elif "--gen-mutants" in opts:
            n = opt("--gen-mutants")
            ms = gen_mutants(None if n == "all" else int(n))
            verdicts, _ = mutation(ms, clean_seconds)
            ms = [dict(m, nasa=v) for m, v in zip(ms, verdicts) if v != "invalid"]
            for m, v in zip(ms, mutation(ms, clean_seconds)[0]):  # a fault whose verdict changes from one run to the next cannot be scored
                if v != m["nasa"]:
                    m["unstable"] = True
            json.dump(ms, open(opt("--mutants"), "w"), indent=1)
            result["mutants"] = [m["nasa"] for m in ms]
        elif "--mutants" in opts and result["passes"]:
            result["mutants"], result["mutant_reasons"] = mutation(json.load(open(opt("--mutants"))), clean_seconds)
        if "--real-bugs" in opts and result["passes"]:
            result["real_bugs"] = real_bugs(json.load(open(opt("--real-bugs")))["bugs"], clean_seconds)
        if "--versions" in opts:
            result["versions"] = versions(json.load(open(opt("--versions"))))


result = {"app": app, "unit": unit, "candidate": cand, "started": time.strftime("%F %T")}
t0 = time.time()
source = opt("--source")
try:
    if "--qualify" in opts:
        ms = json.load(open(opt("--mutants")))
        result["qualified"] = qualify(ms)
        json.dump(ms, open(opt("--mutants"), "w"), indent=1)
    elif "--write-faulty" in opts:
        result["faulty"] = write_faulty(json.load(open(opt("--real-bugs")))["bugs"], opt("--write-faulty"))
    else:
        score()
finally:
    restore(TEST_REL); restore(SRC_REL)
    result["seconds"] = round(time.time() - t0, 1)
    json.dump(result, open(out_path, "w"), indent=1)
print(json.dumps({k: v for k, v in result.items() if k not in ("build_errors",)})[:900])
