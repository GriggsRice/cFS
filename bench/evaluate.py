"""Scores unit-test files written by any tool, the same way the reference runs were scored.

usage: evaluate.py <tag> <dir> [unit ...]     score the test files found in <dir>, save them under results/<tag>/
       evaluate.py --nasa [unit ...]          re-create NASA's baseline (results/nasa/) on this machine
       evaluate.py --rescore <tag> [--faults mutants_all] [unit ...]
                                              run the saved test files of an earlier run against another set of planted
                                              faults (see faults.py); read the outcome with analyze.py --faults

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


def planted(unit, verdicts, faults="mutants"):
    """Detected and total planted faults, leaving out the ones marked unstable or equivalent."""
    keep = rm.scored(json.load(open(os.path.join(rm.BENCH, faults, f"{unit}.json"))))
    return f"{sum(verdicts[i] == 'killed' for i in keep if i < len(verdicts))}/{len(keep)}"


def nasa(units):
    for app, unit in TARGETS:
        if units and unit not in units:
            continue
        s = rm.run_scorer(app, unit, "nasa", os.path.join(rm.BENCH, "results", "nasa", f"{unit}.json"), rm.fault_options(unit))
        m = s.get("mutants") or []
        print(f"nasa {unit}: {s['build_errors'][-400:]}" if s.get("scorer_failed") else
              f"nasa {unit:22s} passes {s.get('passes')}  planted {planted(unit, m)}  real {s.get('real_bugs')}", flush=True)


def rescore(tag, faults, units):
    for app, unit in TARGETS:
        d = os.path.join(rm.BENCH, "results", tag, unit)
        if (units and unit not in units) or not os.path.exists(os.path.join(d, "run.json")):
            continue
        r = json.load(open(os.path.join(d, "run.json")))
        test = os.path.join(d, f"attempt{r.get('scored_version') or len(r['attempts'])}.c")  # the version the run was scored on
        if not r["attempts"][-1].get("passes") or not os.path.exists(test):
            print(f"{unit:22s} skipped: {'its tests do not pass' if os.path.exists(test) else 'the test file was not kept with the results'}", flush=True)
            continue
        s = rm.run_scorer(app, unit, test, os.path.join(d, f"{faults}.json"), ["--mutants", f"/bench/{faults}/{unit}.json"], timeout=7200)
        print(f"{unit:22s} passes {s.get('passes')}  planted {planted(unit, s.get('mutants') or [], faults)}", flush=True)


def main():
    args = sys.argv[1:]
    if args[:1] == ["--nasa"]:
        return nasa(args[1:])
    if args[:1] == ["--rescore"] and len(args) > 1:
        faults = "mutants_all"
        if "--faults" in args:
            i = args.index("--faults"); faults = args[i + 1]; del args[i:i + 2]
        return rescore(args[1], faults, args[2:])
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
             "flaky": bool(s.get("flaky")), "checks": r.get("total"), "failed": r.get("failed"), "coverage": s.get("coverage"), "mutants": s.get("mutants"),
             "mutant_reasons": s.get("mutant_reasons"), "real_bugs": s.get("real_bugs"),
             "no_code": False, "scorer_failed": bool(s.get("scorer_failed"))}
        json.dump({"model": tag, "app": app, "unit": unit, "source": os.path.relpath(found, d), "attempts": [a]}, open(os.path.join(out, "run.json"), "w"), indent=1)
        m = a["mutants"] or []
        print(f"{unit:22s} built {a['built']}  passes {a['passes']}  coverage {a['coverage']}  planted {planted(unit, m)}  real {a['real_bugs']}", flush=True)
    if missing:
        print(f"\nno test file found for {len(missing)} files: {' '.join(missing)}")
    subprocess.run([sys.executable, os.path.join(rm.BENCH, "tabulate.py"), tag])


if __name__ == "__main__":
    main()
