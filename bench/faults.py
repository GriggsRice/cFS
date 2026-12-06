"""Makes and checks sets of planted faults.

usage: faults.py all [unit ...]             every fault the operators give for each file, with NASA's verdict -> mutants_all/
       faults.py qualify <dir> [unit ...]   mark the faults in bench/<dir>/ that cannot be scored fairly

mutants/ holds a sample of about 25 faults per file, which is quick to run. mutants_all/ holds every fault the same
operators produce (a few hundred per file), for comparisons that need the numbers to be firm.

Qualifying marks two kinds of fault, which the scorer then skips and the tables leave out:
  equivalent  the compiler produces the same code as for the unchanged source, so no test could detect it
  unstable    the fault makes the source read an uninitialized variable, so its verdict is not repeatable
A fault whose verdict changes between two runs of NASA's tests is marked unstable as well, when the set is made.
"""
import json, os, sys
import run_models as rm

TARGETS = rm.TARGETS + rm.REAL_TARGETS + rm.OSAL_TARGETS


def qualify(app, unit, d):
    out = os.path.join(rm.BENCH, ".cache", "faults", f"{unit}.qualify.json")
    r = rm.run_scorer(app, unit, "nasa", out, ["--mutants", f"/bench/{d}/{unit}.json", "--qualify"])
    if "qualified" not in r:
        raise SystemExit(f"{unit}: qualifying failed: {json.dumps(r)[:400]}")
    return r["qualified"]


def make_all(app, unit):
    path = os.path.join(rm.BENCH, "mutants_all", f"{unit}.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    out = os.path.join(rm.BENCH, ".cache", "faults", f"{unit}.json")
    r = rm.run_scorer(app, unit, "nasa", out, ["--gen-mutants", "all", "--mutants", f"/bench/mutants_all/{unit}.json"], timeout=7200)
    if not r.get("passes") or not os.path.exists(path):
        raise SystemExit(f"{unit}: making the faults failed: {json.dumps(r)[:400]}")
    marks = qualify(app, unit, "mutants_all")
    ms = json.load(open(path))
    keep = rm.scored(ms)
    print(f"{unit:22s} faults {len(ms):4d}  equivalent {marks['equivalent']:3d}  unstable {marks['unstable']:3d}"
          f"  scored {len(keep):4d}  NASA detects {sum(ms[i]['nasa'] == 'killed' for i in keep)}", flush=True)


def main():
    args = sys.argv[1:]
    if args[:1] == ["all"]:
        for app, unit in TARGETS:
            if not args[1:] or unit in args[1:]:
                make_all(app, unit)
    elif args[:1] == ["qualify"] and len(args) > 1:
        for app, unit in TARGETS:
            if (not args[2:] or unit in args[2:]) and os.path.exists(os.path.join(rm.BENCH, args[1], f"{unit}.json")):
                print(f"{unit:22s} {qualify(app, unit, args[1])}", flush=True)
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main()
