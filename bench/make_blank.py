"""Writes a copy of the cFS tree for a test-writing tool to work in: no NASA tests for the files being evaluated.

usage: make_blank.py <dest> [--src <tree>]

Left out of the copy: git history (.git), this bench/ directory (it holds the planted faults, the real-bug patches and
other models' results) and build output. Each test file being evaluated is replaced by a placeholder that compiles and
registers no tests, so the tree still builds. For the apps of the real-bug set every NASA test file of the app is
replaced, as in the reference runs, where the model saw no test from the app it was writing for.
The tool should write each test over its placeholder, at the same path. evaluate.py then scores the tree.
"""
import glob, os, shutil, sys
import run_models as rm
import run_tools as rt

MARK = "PLACEHOLDER (cFS unit-test evaluation)"


def placeholder(app, unit, evaluated):
    """A test file that builds, links and reports that nothing has been written.

    It has to register one test: a file that uses nothing from UT-Assert does not link, because the linker then takes
    the application entry point from the OSAL BSP instead of from the test framework.
    """
    src = rt.target_paths(app, unit)[0] if evaluated else None
    what = (f"the tests for {src} have been removed. Write them in this file." if evaluated
            else "this test file is hidden for the evaluation and is not scored.")
    head = f"/* {MARK}: {what} */\n"
    body = 'static void Placeholder(void)\n{\n    UtAssert_Failed("No tests have been written for this file");\n}\n\n'
    if app == "osal":
        layer = unit.split("-", 1)[0]
        return (head + f'#include "os-{layer}-coveragetest.h"\n\n' + body + "void Osapi_Test_Setup(void)\n{\n}\n\nvoid Osapi_Test_Teardown(void)\n{\n}\n\n"
                "void UtTest_Setup(void)\n{\n    UtTest_Add(Placeholder, Osapi_Test_Setup, Osapi_Test_Teardown, \"Placeholder\");\n}\n")
    return head + '#include "utassert.h"\n#include "uttest.h"\n\n' + body + 'void UtTest_Setup(void)\n{\n    UtTest_Add(Placeholder, NULL, NULL, "Placeholder");\n}\n'


def main():
    args = sys.argv[1:]
    src = rm.CFS
    if "--src" in args:
        i = args.index("--src"); src = os.path.abspath(args[i + 1]); del args[i:i + 2]
    if len(args) != 1:
        raise SystemExit(__doc__)
    dest = os.path.abspath(args[0])
    if os.path.exists(dest):
        raise SystemExit(f"{dest} already exists")
    if not os.path.exists(os.path.join(src, "cfe", "CMakeLists.txt")):
        raise SystemExit("the submodules are not checked out: run git submodule update --init --recursive")

    def skip(d, names):
        top = os.path.abspath(d) == src
        return [n for n in names if n == ".git" or n == "__pycache__" or (top and (n == "bench" or n.startswith("build")))]
    shutil.copytree(src, dest, ignore=skip, symlinks=True)
    targets = rm.TARGETS + rm.REAL_TARGETS + rm.OSAL_TARGETS
    wanted = []
    for app, unit in targets:
        rel = rt.target_paths(app, unit)[1]
        open(os.path.join(dest, rel), "w").write(placeholder(app, unit, True))
        wanted.append(rel)
    hidden = 0
    for app in sorted({a for a, _ in rm.REAL_TARGETS}):  # no NASA test from these apps stays visible
        for f in glob.glob(os.path.join(dest, "apps", app, "unit-test", "*_tests.c")):
            if os.path.relpath(f, dest) not in wanted:
                open(f, "w").write(placeholder(app, os.path.basename(f)[:-len("_tests.c")], False)); hidden += 1
    open(os.path.join(dest, "TESTS_TO_WRITE.txt"), "w").write(
        "Write a unit-test file at each path below (each holds a placeholder now). The file under test is named beside it.\n\n" +
        "".join(f"{rt.target_paths(a, u)[1]}    tests    {rt.target_paths(a, u)[0]}\n" for a, u in targets))
    print(f"{dest}: {len(wanted)} test files to write (listed in TESTS_TO_WRITE.txt), {hidden} other test files hidden")


if __name__ == "__main__":
    main()
