# Unit-test evaluation for cFS

This branch adds one directory, `bench/`, to NASA's cFS bundle. It answers one question about a tool that writes
unit tests: **are the tests it writes at least as effective as the ones NASA's engineers wrote for the same file?**

Nothing in cFS itself is changed. The submodules stay at the commits NASA's `dev` branch pinned at `0ca2363`.

## What is measured

For each source file the tool writes one test file from scratch. That file is then

1. built against the untouched source (warnings are errors),
2. run: every check must pass, with no test-setup failures,
3. measured for line and branch coverage of the source file,
4. run against **planted faults**: small changes to the source (a flipped comparison, a dropped call). A fault counts
   as detected when a test fails. There are 738; 30 of them are marked `unstable` and not scored, because they make
   the source read an uninitialized variable, so their verdict changes from run to run,
5. for files with one, run against **real historical bugs**: a fix from the project's history is un-applied and the
   tests are run again.

NASA's own test file for the same source goes through the same steps, and the two are compared. A test file is
"at least as effective" when it builds, passes, and detects at least as many planted faults as NASA's.

There are 31 files in three sets:

| Set | Files | Scored on |
|---|---|---|
| default | 10 files of the HK and MD apps | planted faults |
| `real` | 12 files of the CS, DS, FM, HS, SC and CF apps | planted faults and 15 real bugs |
| `osal` | 9 OSAL files | planted faults and 12 real bugs |

## Running it

Needs Docker, Python 3.9 or later, and about 4 GB of disk. The image is Ubuntu 24.04; the reference results were
built with GCC 13.3.0 and CMake 3.28.3 on arm64. cFS builds with warnings as errors, so a different compiler can
change whether a test file builds.

```sh
git clone --recurse-submodules -b unit-test-eval <this repository> cFS
cd cFS
bench/setup.sh                              # builds the image and cFS inside a Docker volume, once
python3 bench/evaluate.py --nasa            # optional: re-create NASA's baseline on this machine (about an hour)

python3 bench/make_blank.py ../cfs-blank    # a copy of the tree without the tests to be written
#   ... point the tool at ../cfs-blank and have it write the files listed in ../cfs-blank/TESTS_TO_WRITE.txt ...
python3 bench/evaluate.py mytool ../cfs-blank
python3 bench/tabulate.py mytool sonnet55 sonnet55_real qwen4 qwen4_real
```

`evaluate.py <tag> <dir>` takes only the test files from `<dir>`; the build, the source and the scoring all use this
checkout. Results land in `bench/results/<tag>/`. Scoring one file takes one to three minutes.

## Conditions the reference runs were held to

To compare like with like, the tool should work under the same conditions:

- **It does not see NASA's test for the file it is writing for.** `make_blank.py` replaces those 31 files with
  placeholders that build and hold one failing test ("No tests have been written for this file"), and leaves out
  git history and this `bench/` directory. For the
  six apps of the `real` set it hides every NASA test file of the app. Other test files stay visible as examples.
- **It may build and run its own tests and read coverage**, as often as it likes. The blank tree builds as it is
  (see below).
- **It never sees the planted faults or the real bugs.** Those are in `bench/mutants/` and `bench/realbugs/`, which
  is why `bench/` must stay out of the tool's reach.
- Record how long the tool spends on each file; the scoring does not capture that.

One difference from the reference runs: for HK and MD the reference prompt included NASA's test for a *different*
file of the same app as a style example. In the blank tree all ten HK and MD tests are placeholders, so the nearest
examples are other apps' tests.

## Building inside the blank tree

The image from `setup.sh` has the toolchain. From the blank tree:

```sh
make native_std.prep && make native_std.install      # configure and build everything, tests included
cd build-native_std/native/default_cpu1
make coverage-hk-hk_app-testrunner                   # rebuild one test program after editing its test file
(cd apps/hk/unit-test && ./coverage-hk-hk_app-testrunner)
```

Test programs are named `coverage-<app>-<file>-testrunner` under `apps/<app>/unit-test/`, and
`coverage-<layer>-<name>-testrunner` under `osal/unit-test-coverage/<layer>/` for OSAL (for example
`coverage-shared-queue-testrunner`). A run ends with a `SUMMARY` line; any `FAIL`, `TSF` or `TTF` line counts as a
failed run in the scoring.

## Reference results

`bench/results/` holds the per-file results of runs made on a 64 GB Apple-silicon machine:

| Tag | What it is |
|---|---|
| `nasa` | NASA's own test files |
| `sonnet55`, `sonnet55_real` | Claude Sonnet 5.5, one prompt plus up to two repair rounds |
| `opus55`, `opus55_real` | Claude Opus 5.5, same protocol; `opus55_real` covers 2 of the 12 files |
| `qwen4`, `qwen4_real` | Qwen4 35B-A3B (4-bit) on the same machine, same protocol; `qwen4_real` covers 4 of the 12 files |

`python3 bench/tabulate.py <tag> ...` prints any of them next to NASA's baseline. No model has been run on the
`osal` set yet; only NASA's baseline exists for it.

`run_models.py` and `run_tools.py` are the runners that produced those results (prompt-and-repair, and a tool-using
mode). They can drive any OpenAI-compatible endpoint: set `LOCAL_URL` to its chat-completions URL.

## Files

| File | Purpose |
|---|---|
| `setup.sh`, `build_tree.sh`, `Dockerfile` | one-time build of the image and of cFS with unit tests enabled |
| `make_blank.py` | the tree a tool works in |
| `evaluate.py` | score a tool's test files; `--nasa` re-creates the baseline |
| `scorer.py` | runs inside the container: build, run, coverage, planted faults, real bugs |
| `tabulate.py` | per-file table for one or more tags, next to NASA |
| `mutants/` | the planted faults for each file, with NASA's verdict on each |
| `realbugs/` | the real bugs: one JSON per file and the fix patches that are un-applied |

## Limits

- Planted faults are a proxy. Detecting more of them means the assertions are sharper; it does not prove more real
  bugs would be found.
- Tests are written against the corrected source, so the real-bug replay asks whether the tests would have noticed
  the bug coming back, not whether they would have found it first.
- NASA's baseline in `results/nasa/` was produced in an arm64 container. Re-create it with `evaluate.py --nasa` when
  running on other hardware.
