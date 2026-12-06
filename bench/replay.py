"""Replays a source file's real history against tests written for an older version of it.

usage: replay.py plan [unit ...]            find, per file, the oldest version that still works in the present tree, and
                                            the commits after it -> replay/<unit>.json and replay/<unit>/
       replay.py nasa [unit ...]            run NASA's tests of that oldest version through the later versions
       replay.py local|claude <model> <tag> [--variant coverage] [unit ...]
                                            have a model write tests against the oldest version, then run them the same
                                            way; kept in results/<tag>/replay/, apart from ordinary runs under the tag
       replay.py report <tag> ...           what each test file did at each later commit, next to NASA's

The other measurements plant faults in, or put bugs back into, the very code the tests were written against. Here the
tests are written first, against the file as it was at an earlier commit, and the file then moves forward through the
commits NASA really made. For each later version this shows which checks fail. A check that fails and later passes
again saw something that NASA went on to repair. A check that fails from some commit to the present marks a change
that stayed: the test would have needed an update there. NASA's own tests from the same earlier commit go through the
same versions, and each commit records whether NASA changed its test file in it.

Only the file under test moves through history. Everything else stays at the present version, so `plan` keeps a
version only if it builds here and NASA's tests of the same commit pass against it.

`plan` needs the file's git history: the submodule if it is a full clone, or CFS_HISTORY=<dir> holding bare mirrors
named like apps_hk.git. The other commands use the versions `plan` saved under replay/.
"""
import json, os, subprocess, sys
import run_models as rm

TARGETS = rm.TARGETS + rm.REAL_TARGETS + rm.OSAL_TARGETS
PLANS = os.path.join(rm.BENCH, "replay")


def paths(app, unit):
    """(submodule, source path in it, test path in it)"""
    if app == "osal":
        layer, name = unit.split("-", 1)
        return "osal", rm.names(app, unit)[0][len("osal/"):], f"src/unit-test-coverage/{layer}/src/coveragetest-{name}.c"
    return f"apps/{app}", f"fsw/src/{unit}.c", f"unit-test/{unit}_tests.c"


def git(repo, *args, check=False):
    p = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, errors="replace")
    if check and p.returncode:
        raise SystemExit(f"git {' '.join(args)} failed in {repo}: {p.stderr.strip()[:300]}")
    return p


def history_repo(module):
    """A repository holding the submodule's whole history."""
    sub = os.path.join(rm.CFS, module)
    # an empty submodule directory would answer with the repository around it, and with that repository's commits
    if os.path.realpath(git(sub, "rev-parse", "--show-toplevel").stdout.strip() or "/") != os.path.realpath(sub):
        raise SystemExit(f"{sub} is not a checked-out submodule: run git submodule update --init --recursive, or point CFS_SRC at a tree that has it")
    if git(sub, "rev-parse", "--is-shallow-repository", check=True).stdout.strip() == "false":
        return sub
    mirror = os.path.join(os.environ.get("CFS_HISTORY", ""), module.replace("/", "_") + ".git")
    if os.environ.get("CFS_HISTORY") and os.path.isdir(mirror):
        return mirror
    raise SystemExit(f"{module} has no history here: run `git -C {module} fetch --unshallow`, or set CFS_HISTORY to a directory of bare mirrors")


def plan(app, unit):
    module, src, test = paths(app, unit)
    repo = history_repo(module)
    head = git(os.path.join(rm.CFS, module), "rev-parse", "HEAD", check=True).stdout.strip()
    # Only the main line (first parents): the states the file really went through there, one after the other. Commits
    # on a branch that was merged later would show the file without changes the main line already had.
    log = git(repo, "log", "--first-parent", "--reverse", "--date=short", "--format=%H%x09%ad%x09%P%x09%s", head, "--", src, check=True).stdout.splitlines()
    commits = []
    for row in log:
        sha, date, parents, subject = row.split("\t", 3)
        parents = parents.split()
        text = git(repo, "show", f"{sha}:{src}")
        if text.returncode or (commits and commits[-1]["text"] == text.stdout):
            continue  # the file is not in this commit, or the commit left its text as it was
        if len(parents) > 1:  # a merge: describe it by the commits it brought in that touched the file
            inner = git(repo, "log", "--no-merges", "--reverse", "--format=%s", f"{parents[0]}..{sha}", "--", src).stdout.splitlines()
            subject = "; ".join(dict.fromkeys(inner)) or subject
        changed = git(repo, "diff", "--name-only", parents[0], sha) if parents else git(repo, "show", "--name-only", "--format=", sha)
        tests = git(repo, "show", f"{sha}:{test}")
        commits.append({"sha": sha, "date": date, "subject": subject, "text": text.stdout, "tests": tests.stdout if tests.returncode == 0 else None,
                        "test_changed": test in changed.stdout.split("\n")})
    d = os.path.join(PLANS, unit)

    def nothing(why):
        """There is nothing to replay for this file: says so, and takes away a plan left from an earlier run."""
        if os.path.exists(os.path.join(PLANS, f"{unit}.json")):
            os.remove(os.path.join(PLANS, f"{unit}.json"))
        print(f"{unit:22s} {why}; no replay", flush=True)
    if not commits or commits[-1]["text"] != open(os.path.join(rm.CFS, module, src), errors="replace").read():
        return nothing("history does not end at the present source")
    # walk back from the present while each version builds here and NASA's tests of the same commit pass against it
    first, scratch = len(commits), os.path.join(rm.BENCH, ".cache", "replay", unit)
    for i in range(len(commits) - 1, -1, -1):
        c = commits[i]
        if c["tests"] is None:
            break
        s_path, t_path = rm.keep(os.path.join(scratch, "source.c"), c["text"]), rm.keep(os.path.join(scratch, "tests.c"), c["tests"])
        r = rm.run_scorer(app, unit, t_path, os.path.join(scratch, f"probe_{c['sha'][:10]}.json"), ["--source", rm.inbench(s_path)])
        if r.get("scorer_failed"):
            raise SystemExit(f"{unit}: {r['build_errors']}")
        if not r.get("passes"):
            if i == len(commits) - 1:  # the present source with NASA's present tests: this one has to pass
                raise SystemExit(f"{unit}: the present version does not pass here, so nothing can be replayed: {json.dumps(r)[:600]}")
            break
        first = i
    kept = commits[first:]
    if len(kept) < 2:
        return nothing(f"{len(commits):3d} versions in history, none before the present one works in this tree")
    versions, files = [], {f"nasa_tests_{kept[0]['sha'][:8]}.c": kept[0]["tests"]}
    for n, c in enumerate(kept):
        name = f"{c['sha'][:8]}.c"  # named by commit, so a name never comes to hold other content
        files[name] = c["text"]
        versions.append({"id": f"v{n:02d}", "sha": c["sha"], "date": c["date"], "subject": c["subject"], "test_changed": c["test_changed"], "file": name})
    os.makedirs(d, exist_ok=True)
    for f in os.listdir(d):
        if f not in files:
            os.remove(os.path.join(d, f))
    for name, text in files.items():
        if not os.path.exists(os.path.join(d, name)):
            open(os.path.join(d, name), "w").write(text)
    json.dump({"app": app, "unit": unit, "module": module, "source": src, "test": test, "nasa_tests": f"nasa_tests_{kept[0]['sha'][:8]}.c", "versions": versions}, open(os.path.join(PLANS, f"{unit}.json"), "w"), indent=1)
    print(f"{unit:22s} {len(commits):3d} versions in history, replay starts at {kept[0]['date']} {kept[0]['sha'][:8]} with {len(kept) - 1} later versions", flush=True)


def load(unit):
    path = os.path.join(PLANS, f"{unit}.json")
    return json.load(open(path)) if os.path.exists(path) else None


def plans(units):
    return [p for p in (load(u) for _, u in TARGETS if not units or u in units) if p]


def start_and_later(p):
    """The version the tests are written against, and the later versions as the scorer wants them."""
    d = os.path.join(PLANS, p["unit"])
    return os.path.join(d, p["versions"][0]["file"]), [{"id": v["id"], "path": rm.inbench(os.path.join(d, v["file"]))} for v in p["versions"][1:]]


def nasa(units):
    for p in plans(units):
        source, later = start_and_later(p)
        d = os.path.join(rm.BENCH, "results", "nasa_replay")
        vfile = rm.keep(os.path.join(rm.BENCH, ".cache", "replay", p["unit"], "versions.json"), json.dumps(later))
        s = rm.run_scorer(p["app"], p["unit"], os.path.join(PLANS, p["unit"], p["nasa_tests"]), os.path.join(d, f"{p['unit']}.json"),
                          ["--source", rm.inbench(source), "--versions", rm.inbench(vfile)])
        print(f"nasa {p['unit']:22s} passes at the start {s.get('passes')}  later: {' '.join(v['status'] for v in s.get('versions') or [])}", flush=True)


def outcome(tag, unit):
    """(passes at the start, per-version results) for one test file, or None if there is no usable run."""
    if tag == "nasa":
        path = os.path.join(rm.BENCH, "results", "nasa_replay", f"{unit}.json")
        s = json.load(open(path)) if os.path.exists(path) else {}
        return (bool(s.get("passes")), s.get("versions") or []) if s else None
    path = os.path.join(rm.result_dir(tag, unit, subdir="replay"), "run.json")
    if not os.path.exists(path):
        return None
    a = json.load(open(path))["attempts"][-1]
    return bool(a.get("passes")), a.get("versions") or []


def alarms(versions):
    """Where a test file first objects to the moving source, and whether each objection later goes away.

    Returns (repaired, lasting): lists of version ids. A failure is followed check by check; a run that crashes,
    hangs or does not build counts as one failure of the whole file, and says nothing about single checks, so the
    checks that were failing before it are taken to be failing still.
    """
    failing = []
    for v in versions:
        whole = v.get("status") in ("crash", "timeout", "no_build")
        failing.append((failing[-1] - {"(whole file)"} if failing else set()) | {"(whole file)"} if whole else set(v.get("fail_ids") or []))
    repaired, lasting = set(), set()
    for i, now in enumerate(failing):
        for check in now - (failing[i - 1] if i else set()):  # starts failing at this version
            ends = next((k for k in range(i + 1, len(failing)) if check not in failing[k]), None)
            (lasting if ends is None else repaired).add(versions[i]["id"])
    return sorted(repaired), sorted(lasting)


def report(tags):
    for tag in tags:
        print(f"== {tag}")
        totals = dict(files=0, steps=0, m_rep=0, m_last=0, n_rep=0, n_last=0, only_model=0, only_nasa=0, quiet=0)
        for p in plans([]):
            mine, base = outcome(tag, p["unit"]), outcome("nasa", p["unit"])
            if not mine or not base:
                continue
            later = p["versions"][1:]
            if not mine[0]:
                print(f"{p['unit']:22s} the tests do not pass against the version they were written for; not replayed")
                continue
            totals["files"] += 1; totals["steps"] += len(later)
            (m_rep, m_last), (n_rep, n_last) = alarms(mine[1]), alarms(base[1])
            print(f"{p['unit']} (tests written against {p['versions'][0]['date']} {p['versions'][0]['sha'][:8]})")
            for v in later:
                def mark(rep, last):
                    return "fails, later passes again" if v["id"] in rep else "fails from here on" if v["id"] in last else "-"
                m, n = mark(m_rep, m_last), mark(n_rep, n_last)
                totals["only_model"] += m != "-" and n == "-" and not v["test_changed"]
                totals["only_nasa"] += n != "-" and m == "-"
                totals["quiet"] += m == "-" and v["test_changed"]
                print(f"  {v['date']} {v['sha'][:8]} {v['subject'][:58]:58s} | NASA changed its tests: {'yes' if v['test_changed'] else 'no ':3s} | NASA's old tests: {n:25s} | {tag}: {m}")
            totals["m_rep"] += len(m_rep); totals["m_last"] += len(m_last); totals["n_rep"] += len(n_rep); totals["n_last"] += len(n_last)
        t = totals
        print(f"TOTAL {t['files']} files, {t['steps']} later versions")
        print(f"  new failures that later went away (something NASA went on to repair): {tag} {t['m_rep']}, NASA's old tests {t['n_rep']}")
        print(f"  new failures that stayed (the test would have needed an update):      {tag} {t['m_last']}, NASA's old tests {t['n_last']}")
        print(f"  versions where only {tag} failed and NASA left its own tests alone: {t['only_model']}")
        print(f"  versions where only NASA's old tests failed: {t['only_nasa']};  where NASA changed its tests and {tag} noticed nothing: {t['quiet']}")


def main():
    args = sys.argv[1:]
    if args[:1] == ["plan"]:
        for app, unit in TARGETS:
            if not args[1:] or unit in args[1:]:
                plan(app, unit)
    elif args[:1] == ["nasa"]:
        nasa(args[1:])
    elif args[:1] == ["report"] and len(args) > 1:
        report(args[1:])
    elif args[:1] in (["local"], ["claude"]) and len(args) >= 3:
        opts, units = rm.arguments(args[3:])
        if opts["set"] or opts["variant"] == "interface":
            raise SystemExit("replay takes its files from replay/; the only variant it runs is coverage")
        todo = []
        for p in plans(units):
            source, later = start_and_later(p)
            todo.append(dict(app=p["app"], unit=p["unit"], variant=opts["variant"], source=source, versions=later, subdir="replay"))
        rm.drive(args[0], args[1], args[2], todo)
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main()
