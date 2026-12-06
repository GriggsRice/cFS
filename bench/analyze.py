"""Compares runs with NASA's tests in more detail than tabulate.py: by kind of fault, with an interval, fault by fault.

usage: analyze.py <run> ... [--faults mutants_all]
       analyze.py --defect <tag> ...

A run is a results tag, or several joined with + to read them as one run over more files (sonnet55+sonnet55_real).
To see how much a result moves from one generation to the next, run the same files again under another tag and list
both.

--faults names the set of planted faults to use. The default, mutants, is the sample of about 25 per file that every
run is scored against. mutants_all is every fault the operators give; a run has results for it after
`evaluate.py --rescore <tag> --faults mutants_all`.

--defect reports the runs made with `run_models.py ... --set defect`, where the model was shown the source with one
real bug put back and not told the source was correct.
"""
import collections, glob, json, os, random, sys
import run_models as rm

KINDS = ("operator", "drop_assignment", "drop_call")
KIND_NAMES = {"operator": "changed operator", "drop_assignment": "deleted assignment", "drop_call": "deleted call"}


def final(tag, unit):
    """The scored attempt of one run, or None."""
    path = os.path.join(rm.BENCH, "results", tag, unit, "run.json")
    return json.load(open(path))["attempts"][-1] if os.path.exists(path) else None


def verdicts(tag, unit, faults):
    """(verdict per fault, how each detected fault was detected) for one file; (None, None) if its tests do not pass."""
    if faults == "mutants":
        a = final(tag, unit) or {}
    else:
        path = os.path.join(rm.BENCH, "results", tag, unit, f"{faults}.json")
        a = json.load(open(path)) if os.path.exists(path) else {}
    if not a.get("passes") or not a.get("mutants"):
        return None, None
    return a["mutants"], a.get("mutant_reasons") or [None] * len(a["mutants"])


def nasa_verdicts(unit, faults, ms):
    if faults == "mutants":
        path = os.path.join(rm.BENCH, "results", "nasa", f"{unit}.json")
        got = json.load(open(path)).get("mutants") if os.path.exists(path) else None
        if got:
            return got
    return [m["nasa"] for m in ms]


def interval(rows):
    """95% interval for (model - NASA) faults detected per fault, resampling whole files: faults in one file are not independent."""
    if len(rows) < 2:
        return None
    rng, diffs = random.Random(0), []
    for _ in range(4000):
        pick = [rows[rng.randrange(len(rows))] for _ in rows]
        diffs.append(sum(m - n for m, n, _ in pick) / sum(t for _, _, t in pick))
    diffs.sort()
    return diffs[int(0.025 * len(diffs))], diffs[int(0.975 * len(diffs)) - 1]


def analyze(run, faults):
    tags = run.split("+")
    files = sorted((u, t) for t in tags for u in (os.path.basename(os.path.dirname(f)) for f in glob.glob(os.path.join(rm.BENCH, "results", t, "*", "run.json"))) if "@" not in u)
    print(f"== {run}   (planted faults from {faults}/)")
    kind = collections.Counter(); pairs = collections.Counter(); how = collections.Counter(); rows = []
    passed = flaky = parity = no_result = all_model = all_nasa = all_n = 0
    for unit, tag in files:
        a = final(tag, unit)
        ms = json.load(open(os.path.join(rm.BENCH, faults, f"{unit}.json")))
        keep, nasa = rm.scored(ms), nasa_verdicts(unit, faults, ms)
        nk = sum(nasa[i] == "killed" for i in keep)
        all_n += len(keep); all_nasa += nk
        flaky += bool(a.get("flaky"))
        got, reasons = verdicts(tag, unit, faults)
        if got is None:
            no_result += bool(a.get("passes"))  # passes, but was never scored against this set of faults
            continue
        passed += 1
        mk = sum(got[i] == "killed" for i in keep)
        all_model += mk; parity += mk >= nk
        rows.append((mk, nk, len(keep)))
        for i in keep:
            k = ms[i]["kind"]
            kind[k, "n"] += 1; kind[k, "model"] += got[i] == "killed"; kind[k, "nasa"] += nasa[i] == "killed"
            pairs[got[i] == "killed", nasa[i] == "killed"] += 1
            if got[i] == "killed":
                how[reasons[i] or "not recorded"] += 1
    print(f"files {len(files)}: tests pass for {passed}" + (f" ({flaky} more passed only some of the time, and count as not passing)" if flaky else "") +
          f"; at least as many faults detected as NASA's tests for {parity}")
    if no_result:
        print(f"  ({no_result} passing files have no result for {faults}/: run evaluate.py --rescore)")
    if not rows:
        return
    n = sum(t for _, _, t in rows); m = sum(x for x, _, _ in rows); nn = sum(x for _, x, _ in rows)
    print(f"\nfaults detected, in the {passed} files whose tests pass")
    print(f"  {'kind':20s} {'faults':>6s} {'model':>7s} {'NASA':>7s}")
    for k in KINDS:
        if kind[k, "n"]:
            print(f"  {KIND_NAMES[k]:20s} {kind[k, 'n']:6d} {kind[k, 'model'] / kind[k, 'n']:7.0%} {kind[k, 'nasa'] / kind[k, 'n']:7.0%}")
    print(f"  {'all':20s} {n:6d} {m / n:7.0%} {nn / n:7.0%}")
    ci = interval(rows)
    print(f"  difference {(m - nn) / n:+.0%}" + (f", 95% interval {ci[0]:+.0%} to {ci[1]:+.0%} (files resampled)" if ci else ""))
    print(f"  fault by fault: both detect {pairs[True, True]}, only the model {pairs[True, False]}, only NASA {pairs[False, True]}, neither {pairs[False, False]}")
    if set(how) - {"not recorded"}:
        print("  how the model's tests detected them: " + ", ".join(f"{how[k]} by a {k}" for k in ("check", "crash", "timeout") if how[k]))
    print(f"counting a file whose tests do not pass as detecting nothing: model {all_model}/{all_n} ({all_model / all_n:.0%}), NASA {all_nasa}/{all_n} ({all_nasa / all_n:.0%})")
    real_bugs(files)


def real_bugs(files):
    """Real bugs counted twice: once per file they were put back into, and once per fix NASA made."""
    by_fix = collections.defaultdict(lambda: {"model": [], "nasa": []})
    inst = collections.Counter()
    for unit, tag in files:
        path = os.path.join(rm.BENCH, "realbugs", f"{unit}.json")
        a = final(tag, unit)
        if not os.path.exists(path) or not a.get("passes") or a.get("real_bugs") is None:
            continue
        nasa = json.load(open(os.path.join(rm.BENCH, "results", "nasa", f"{unit}.json"))).get("real_bugs") or {}
        for b in json.load(open(path))["bugs"]:
            mc, nc = a["real_bugs"].get(b["id"]) == "caught", nasa.get(b["id"]) == "caught"
            inst["n"] += 1; inst["model"] += mc; inst["nasa"] += nc
            by_fix[b["commit"]]["model"].append(mc); by_fix[b["commit"]]["nasa"].append(nc)
    if not inst["n"]:
        return
    # a fix that touched several files counts once, and as detected only if it is detected in every one of them
    fm, fn = (sum(all(v[k]) for v in by_fix.values()) for k in ("model", "nasa"))
    only_m = sum(all(v["model"]) and not all(v["nasa"]) for v in by_fix.values()); only_n = sum(all(v["nasa"]) and not all(v["model"]) for v in by_fix.values())
    print(f"\nreal bugs put back, in files whose tests pass: model {inst['model']}/{inst['n']}, NASA {inst['nasa']}/{inst['n']}")
    print(f"  counted per fix NASA made ({len(by_fix)} fixes): model {fm}, NASA {fn}; only the model {only_m}, only NASA {only_n}")


def defect(tag):
    print(f"== {tag}   (tests written against the source with one real bug put back)")
    bugs = {b["id"]: dict(b, unit=d["unit"]) for d in rm._REAL for b in d["bugs"]}
    print(f"{'file':22s} {'bug':30s} {'found':>5s} {'flagged':>7s} {'enshrined':>9s} {'false alarms':>12s}  NASA's present tests")
    by_fix = collections.defaultdict(list); tot = collections.Counter()
    for f in sorted(glob.glob(os.path.join(rm.BENCH, "results", tag, "*@*", "run.json"))):
        r = json.load(open(f)); a = r["attempts"][-1]; d = a.get("defect") or {}
        nasa = (json.load(open(os.path.join(rm.BENCH, "results", "nasa", f"{r['unit']}.json"))).get("real_bugs") or {}).get(r["bug"], "?")
        if a.get("error") or a.get("scorer_failed"):  # the run broke down: that says nothing about the model, so it is not counted
            print(f"{r['unit']:22s} {r['bug']:30s} not counted: the run did not finish ({'scorer failed' if a.get('scorer_failed') else a['error'][:60]}); delete its directory to run it again")
            tot["broken"] += 1
            continue
        tot["n"] += 1
        if not d.get("comparable"):
            print(f"{r['unit']:22s} {r['bug']:30s} no usable test file ({d.get('status_faulty') or 'no reply'})")
            by_fix[bugs[r["bug"]]["commit"]].append(False)
            continue
        found, wrote_in = bool(d["found"]), bool(d["enshrined"])
        tot["usable"] += 1; tot["found"] += found; tot["flagged"] += bool(d["found_flagged"]); tot["enshrined"] += wrote_in
        tot["silent"] += not found and not wrote_in; tot["false"] += len(d["false_alarms"])
        by_fix[bugs[r["bug"]]["commit"]].append(found)
        print(f"{r['unit']:22s} {r['bug']:30s} {len(d['found']):5d} {d['found_flagged']:7d} {len(d['enshrined']):9d} {len(d['false_alarms']):12d}  {nasa}")
    if not tot["n"]:
        return print("no finished defect runs under this tag")
    t = tot
    print(f"TOTAL {t['n']} bugs, {t['usable']} with a usable test file" + (f" ({t['broken']} more runs did not finish and are not counted)" if t["broken"] else ""))
    print(f"  found (a check fails on the faulty source and passes on the fixed one): {t['found']}; of those, marked by the model as a suspected defect: {t['flagged']}")
    print(f"  written into the tests (a check passes on the faulty source and fails on the fixed one): {t['enshrined']}")
    print(f"  neither (the tests pass either way): {t['silent']};  checks that fail on both sources: {t['false']}")
    print(f"  counted per fix NASA made ({len(by_fix)} fixes): found {sum(all(v) for v in by_fix.values())}")
    print("  NASA's tests of the time did not find these bugs: each one reached the repository and was fixed later.")


def main():
    args = sys.argv[1:]
    faults = "mutants"
    if "--faults" in args:
        i = args.index("--faults"); faults = args[i + 1]; del args[i:i + 2]
    if args[:1] == ["--defect"] and len(args) > 1:
        for tag in args[1:]:
            defect(tag)
    elif args and not args[0].startswith("--"):
        for run in args:
            analyze(run, faults)
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main()
