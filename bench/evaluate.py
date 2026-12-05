"""Scores unit-test files written by any tool, the same way the reference runs were scored.

usage: evaluate.py <tag> <dir> [unit ...]     score the test files found in <dir>, save them under results/<tag>/
       evaluate.py --nasa [unit ...]          re-create NASA's baseline (results/nasa/) on this machine

<dir> is normally the tree from make_blank.py after the tool has written its tests. A flat directory of test files also
works: hk_app_tests.c for an app file; shared-queue.c or shared/coveragetest-queue.c for an OSAL file.
Each file is built against the untouched source, run, measured for coverage, then run against the planted faults and
the real historical bugs. Nothing from <dir> but the test file itself is used.
"""
import glob, json, os, shutil, subprocess, sys
import run_models as rm
import run_tools as rt
from make_blank import MARK

TARGETS = rm.TARGETS + rm.REAL_TARGETS + rm.OSAL_TARGETS


def find(d, app, unit):
    test_rel = rt.target_paths(app, unit)[1]
    base = os.path.basename(test_rel)
    cands = [os.path.join(d, test_rel)]
    if app == "osal":
        layer = unit.split("-", 1)[0]
        cands += [os.path.join(d, unit + ".c"), os.path.join(d, layer, base)]
    else:
        cands += [os.path.join(d, base)] + glob.glob(os.path.join(d, "**", base), recursive=True)
    for c in cands:
        if os.path.isfile(c) and MARK not in open(c, errors="replace").read(400):
            return c
    return None


def planted(unit, verdicts):
    """Detected and total planted faults, leaving out the ones marked unstable."""
    ms = json.load(open(os.path.join(rm.BENCH, "mutants", f"{unit}.json")))
    keep = [i for i, m in enumerate(ms) if not m.get("unstable")]
    return f"{sum(verdicts[i] == 'killed' for i in keep if i < len(verdicts))}/{len(keep)}"


def nasa(units):
    for app, unit in TARGETS:
        if units and unit not in units:
            continue
        out = os.path.join(rm.BENCH, "results", "nasa", f"{unit}.json")
        cmd = ["docker", "run", "--rm", "-v", f"{rm.CFS}:/src:ro", "-v", f"{rm.BENCH}:/bench", "-v", os.environ.get("CFS_WORK_VOLUME", "cfs-work") + ":/work", rm.IMAGE,
               "python3", "/bench/scorer.py", app, unit, "nasa", f"/bench/results/nasa/{unit}.json", "--mutants", f"/bench/mutants/{unit}.json"]
        if os.path.exists(os.path.join(rm.BENCH, "realbugs", f"{unit}.json")):
            cmd += ["--real-bugs", f"/bench/realbugs/{unit}.json"]
        p = subprocess.run(cmd, capture_output=True, text=True)
        s = json.load(open(out)) if p.returncode == 0 and os.path.exists(out) else {}
        m = s.get("mutants") or []
        print(f"nasa {unit:22s} passes {s.get('passes')}  planted {planted(unit, m)}  real {s.get('real_bugs')}" if s else f"nasa {unit}: scorer failed: {(p.stdout + p.stderr)[-400:]}", flush=True)


def main():
    args = sys.argv[1:]
    if args[:1] == ["--nasa"]:
        return nasa(args[1:])
    if len(args) < 2:
        raise SystemExit(__doc__)
    tag, d, units = args[0], os.path.abspath(args[1]), args[2:]
    missing = []
    for app, unit in TARGETS:
        if units and unit not in units:
            continue
        found = find(d, app, unit)
        if not found:
            missing.append(unit); continue
        out = os.path.join(rm.BENCH, "results", tag, unit)
        os.makedirs(out, exist_ok=True)
        shutil.copyfile(found, os.path.join(out, "attempt1.c"))
        s = rm.score(app, unit, os.path.join(out, "attempt1.c"), os.path.join(out, "attempt1.json"))
        r = s.get("run") or {}
        a = {"seconds": None, "test_lines": open(found, errors="replace").read().count("\n"), "built": bool(s.get("built")), "passes": bool(s.get("passes")),
             "checks": r.get("total"), "failed": r.get("failed"), "coverage": s.get("coverage"), "mutants": s.get("mutants"), "real_bugs": s.get("real_bugs"),
             "no_code": False, "scorer_failed": bool(s.get("scorer_failed"))}
        json.dump({"model": tag, "app": app, "unit": unit, "source": os.path.relpath(found, d), "attempts": [a]}, open(os.path.join(out, "run.json"), "w"), indent=1)
        m = a["mutants"] or []
        print(f"{unit:22s} built {a['built']}  passes {a['passes']}  coverage {a['coverage']}  planted {planted(unit, m)}  real {a['real_bugs']}", flush=True)
    if missing:
        print(f"\nno test file found for {len(missing)} files: {' '.join(missing)}")
    subprocess.run([sys.executable, os.path.join(rm.BENCH, "tabulate.py"), tag])


if __name__ == "__main__":
    main()
