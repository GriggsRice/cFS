"""Runs inside the build container. Scores one unit-test file for one cFS source file.

usage: scorer.py <app|osal> <unit> <test_file|nasa> <out.json> [--mutants mutants.json] [--gen-mutants N] [--real-bugs bugs.json] [--detail]

Scores: does it build, do its tests pass, line/branch coverage of the target file, and how many planted
bugs (mutants) make the tests fail. Pristine sources are always restored from the read-only /src mount.
"""
import json, os, random, re, shutil, subprocess, sys, time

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


def restore(rel):
    shutil.copyfile(f"{PRISTINE}/{rel}", f"{ROOT}/{rel}")


def build():
    p = subprocess.run(["make", "-C", BUILD, TARGET], capture_output=True, text=True)
    # compiler and linker diagnostics arrive on stderr, with the "in expansion of macro" notes and source excerpts
    errs = [l.replace(ROOT + "/", "") for l in p.stderr.splitlines() if not l.startswith(("make[", "make:"))]
    return p.returncode == 0, "\n".join(errs)[:7000]


def run(timeout=60):
    gcda = f"{OBJDIR}/{GCDA}"
    if os.path.exists(gcda):
        os.remove(gcda)
    try:
        p = subprocess.run([RUNNER], capture_output=True, text=True, timeout=timeout, cwd=os.path.dirname(RUNNER), errors="replace")
    except subprocess.TimeoutExpired:
        return {"rc": None, "timeout": True, "total": 0, "passed": 0, "failed": 0, "fail_lines": ""}
    m = re.search(r"SUMMARY\s+TOTAL::(\d+)\s+PASS::(\d+)\s+FAIL::(\d+)", p.stdout)
    fails = [l for l in p.stdout.splitlines() if l.startswith("[ FAIL]") or "TSF" in l[:8] or "TTF" in l[:8]]
    r = {"rc": p.returncode, "timeout": False, "total": int(m[1]) if m else 0, "passed": int(m[2]) if m else 0,
         "failed": int(m[3]) if m else 0, "summary": bool(m), "fail_lines": "\n".join(fails[:25])[:4000]}
    if not m:
        r["tail"] = (p.stdout[-800:] + p.stderr[-800:])
    return r


def ok(r):
    return r.get("rc") == 0 and r.get("summary") and r["failed"] == 0 and r["total"] > 0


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
    random.Random(f"{app}/{unit}").shuffle(found)
    picked, per_line = [], set()
    for m in found:  # at most one mutant per line, balanced across kinds
        if m["line"] not in per_line and sum(p["kind"] == m["kind"] for p in picked) < n * 0.5:
            picked.append(m); per_line.add(m["line"])
        if len(picked) >= n:
            break
    return sorted(picked, key=lambda m: m["line"])


def mutation(mutants):
    src = open(f"{PRISTINE}/{SRC_REL}").read().split("\n")
    res = []
    try:
        for m in mutants:
            assert src[m["line"]] == m["old"]
            if m.get("unstable"):  # makes the source read an uninitialized variable: the verdict is not repeatable, so it is not scored
                res.append("unstable"); continue
            open(f"{ROOT}/{SRC_REL}", "w").write("\n".join(src[:m["line"]] + [m["new"]] + src[m["line"] + 1:]))
            built, _ = build()
            if not built:
                res.append("invalid"); continue
            res.append("survived" if ok(run(20)) else "killed")
    finally:
        restore(SRC_REL)
        build()
    return res


def real_bugs(bugs):
    """Puts each real, historical bug back into the source (one at a time) and checks whether the tests notice."""
    res, tree = {}, f"{ROOT}/{TREE_REL}"
    try:
        for bug in bugs:
            args = ["--ignore-whitespace", "-C1"] if bug.get("fuzzy") else []
            ap = subprocess.run(["git", "apply", "-R", *args, bug["patch"]], cwd=tree, capture_output=True, text=True)
            if ap.returncode:
                ap = subprocess.run(f"patch -R -p1 --no-backup-if-mismatch -F3 < {bug['patch']}", shell=True, cwd=tree, capture_output=True, text=True)
            if ap.returncode:
                res[bug["id"]] = "invalid"
            else:
                built, _ = build()
                r = run(20) if built else {}
                res[bug["id"]] = "invalid" if not built else ("missed" if ok(r) else "caught")
                if built and not ok(r):  # which checks noticed the bug
                    result.setdefault("real_bug_evidence", {})[bug["id"]] = "timeout" if r.get("timeout") else (r.get("fail_lines") or r.get("tail") or "")[:1500]
            restore(f"{TREE_REL}/{bug['file']}")
    finally:
        restore(SRC_REL)
        build()
    return res


result = {"app": app, "unit": unit, "candidate": cand, "started": time.strftime("%F %T")}
t0 = time.time()
try:
    restore(SRC_REL)
    if cand == "nasa":
        restore(TEST_REL)
    else:
        shutil.copyfile(cand, f"{ROOT}/{TEST_REL}")
    result["built"], result["build_errors"] = build()
    if result["built"]:
        result["run"] = run()
        result["passes"] = bool(ok(result["run"]))
        result["coverage"] = coverage() if result["run"].get("summary") else {"lines": 0.0, "branches_taken": 0.0}
        if "--detail" in opts and result["run"].get("summary"):
            result["uncovered"] = uncovered()
        if "--gen-mutants" in opts:
            ms = gen_mutants(int(opts[opts.index("--gen-mutants") + 1]))
            verdicts = mutation(ms)
            ms = [dict(m, nasa=v) for m, v in zip(ms, verdicts) if v != "invalid"]
            json.dump(ms, open(opts[opts.index("--mutants") + 1], "w"), indent=1)
            result["mutants"] = [m["nasa"] for m in ms]
        elif "--mutants" in opts and result["passes"]:
            result["mutants"] = mutation(json.load(open(opts[opts.index("--mutants") + 1])))
        if "--real-bugs" in opts and result["passes"]:
            result["real_bugs"] = real_bugs(json.load(open(opts[opts.index("--real-bugs") + 1]))["bugs"])
finally:
    restore(TEST_REL); restore(SRC_REL)
    result["seconds"] = round(time.time() - t0, 1)
    json.dump(result, open(out_path, "w"), indent=1)
print(json.dumps({k: v for k, v in result.items() if k not in ("build_errors",)})[:900])
