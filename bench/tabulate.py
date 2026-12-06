"""usage: tabulate.py <tag> [<tag> ...]   Prints per-file results for each run next to NASA's baseline."""
import glob, json, os, sys
B = os.path.dirname(os.path.abspath(__file__))
for tag in sys.argv[1:]:
    tot = dict(files=0, passed=0, first=0, cov=0, k=0, n=0, nk=0, rc=0, rn=0, nrc=0, s=0.0, usd=0.0, onlymodel=[], onlynasa=[])
    print(f"== {tag}\nunit                 pass att lines% br%  planted(model/nasa/of)  real(model/nasa/of)  min   $")
    for f in sorted(glob.glob(f"{B}/results/{tag}/*/run.json")):
        r = json.load(open(f)); u = r["unit"]; at = r["attempts"]; a = at[-1]
        nasa = json.load(open(f"{B}/results/nasa/{u}.json"))
        ms = json.load(open(f"{B}/mutants/{u}.json"))
        keep = [i for i, m in enumerate(ms) if not m.get("unstable") and not m.get("equivalent")]  # faults with a repeatable verdict that a test could detect
        nm = nasa.get("mutants") or [m["nasa"] for m in ms]
        nk, n = sum(nm[i] == "killed" for i in keep), len(keep)
        am = a.get("mutants") or []
        k = sum(am[i] == "killed" for i in keep if i < len(am)) if a.get("passes") else 0
        nr = nasa.get("real_bugs") or {}; mr = (a.get("real_bugs") or {}) if a.get("passes") else {}
        rc = sum(v == "caught" for v in mr.values()); nrc = sum(v == "caught" for v in nr.values())
        s = sum(x.get("seconds") or 0 for x in at); usd = sum(x.get("cost_usd") or 0 for x in at)
        cov = a.get("coverage") or {}
        print(f"{u:20s} {'yes' if a.get('passes') else 'NO ':4s} {len(at)}  {str(cov.get('lines')):6s} {str(cov.get('branches_taken')):6s} {k:3d}/{nk:3d}/{n:3d}            {rc}/{nrc}/{len(nr)}            {s/60:5.1f} {usd:5.2f}")
        tot["files"] += 1; tot["passed"] += bool(a.get("passes")); tot["first"] += bool(at[0].get("passes"))
        tot["cov"] += bool(a.get("passes")) and cov.get("lines") == 100.0 and cov.get("branches_taken") == 100.0
        for key, v in dict(k=k, n=n, nk=nk, rc=rc, rn=len(nr), nrc=nrc, s=s, usd=usd).items(): tot[key] += v
        tot["onlymodel"] += [b for b in nr if mr.get(b) == "caught" and nr[b] != "caught"]
        tot["onlynasa"] += [b for b in nr if nr[b] == "caught" and mr.get(b) != "caught"]
    print(f"TOTAL files {tot['files']} pass {tot['passed']} first-try {tot['first']} full-cov {tot['cov']} | planted {tot['k']}/{tot['n']} (NASA {tot['nk']}) | real {tot['rc']}/{tot['rn']} (NASA {tot['nrc']}) | {tot['s']/60:.0f} min ${tot['usd']:.2f}")
    print("  real bugs only the model catches:", tot["onlymodel"]); print("  real bugs only NASA catches:", tot["onlynasa"])
