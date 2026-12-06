# Unit-test evaluation for cFS

This directory checks how good a tool is at writing unit tests, using NASA's cFS flight software as the test bed.

The idea is simple: NASA's engineers already wrote unit tests for this code. Remove those tests for 31 source files,
have a tool write new ones from scratch, and compare the tool's tests with NASA's.

Nothing in cFS itself is changed. This branch only adds `bench/`.

## How a test file is judged

Each test file the tool writes is:

1. **Built** against the real source code.
2. **Run**, three times. Every check has to pass every time.
3. **Measured for coverage**: how many lines and branches of the source it exercises.
4. **Run against planted faults.** Small bugs are inserted into the source one at a time, such as a flipped
   comparison or a deleted line. A good test fails when the bug is there.
5. **Run against real bugs.** For some files, a bug that NASA once fixed is put back, to see whether the tests notice.

NASA's own test file for the same source goes through the same steps. A tool's test file counts as **at least as
effective as NASA's** when it builds, passes, and catches at least as many planted faults.

## How to run it

You need Docker and Python 3.

```sh
git clone --recurse-submodules -b unit-test-eval <this repository> cFS
cd cFS

bench/setup.sh                              # once: builds the Docker image and cFS
python3 bench/make_blank.py ../cfs-blank    # makes a copy of cFS with the 31 tests removed

# Run your tool on ../cfs-blank. It should write the test files listed in ../cfs-blank/TESTS_TO_WRITE.txt.

python3 bench/evaluate.py mytool ../cfs-blank   # scores what the tool wrote
```

The last command prints one line per file, next to NASA's result for the same file.

## Rules for a fair comparison

- **The tool works only in the blank copy.** That copy has no NASA tests for the 31 files, no git history, and no
  `bench/` directory.
- **Keep `bench/` away from the tool.** It holds the planted faults and the real bugs, which are the answer key.
- **The tool may build and run its own tests** as often as it likes. The blank copy builds as it is:

  ```sh
  make native_std.prep && make native_std.install
  cd build-native_std/native/default_cpu1
  make coverage-hk-hk_app-testrunner
  (cd apps/hk/unit-test && ./coverage-hk-hk_app-testrunner)
  ```

## The 31 files

| Set | Files | Judged on |
|---|---|---|
| HK and MD apps | 10 | planted faults |
| CS, DS, FM, HS, SC and CF apps | 12 | planted faults and 15 real bugs |
| OSAL | 9 | planted faults and 12 real bugs |

## What that comparison leaves open, and how to test it

The comparison above is easy to run, and a tool can come out ahead of NASA on it for reasons that have little to do
with how good its tests are. Each point below has its own experiment.

**1. The tool was told what it would be graded on, and NASA's engineers were not.** The reference prompt asks for
checks precise enough "that a bug introduced into the file would make a test fail", which is the planted-fault test
described in advance. NASA's tests were written to build, pass and cover the code. To ask a model for the same thing:

```sh
python3 bench/run_models.py claude <model> <tag> --variant coverage
```

**2. The tool read the code, so its tests can simply repeat what the code does.** Such tests detect any change, but
they say nothing about whether the code was right. To make the tests come from what the code should do, hide the
function bodies and show the app's requirements instead:

```sh
python3 bench/run_models.py claude <model> <tag> --variant interface
```

**3. Tests written against the present code can never find a bug that is already in it.** The reference runs even
tell the model "the source file is correct; fix the tests". The defect runs show the model the source with one real
bug put back, with the requirements, and do not say whether the source is right. The finished tests are run against
the faulty and the fixed source:

```sh
python3 bench/run_models.py claude <model> <tag> --set defect     # one run per real bug
python3 bench/analyze.py --defect <tag>
```

A check that fails on the faulty source and passes on the fixed one **found** the bug. A check that does the opposite
**wrote the bug into the tests**. NASA's tests of the time found none of these bugs: each one reached the repository.

**4. The real bugs are put back into code the tests were written against.** `replay.py` turns that round. The tests
are written against an earlier version of a file, and the file then moves forward through the commits NASA really
made:

```sh
python3 bench/replay.py nasa                      # NASA's tests of the earlier version: the baseline
python3 bench/replay.py claude <model> <tag>      # a model writes tests against the earlier version
python3 bench/replay.py report <tag>
```

For each later commit the report shows whether checks start to fail, whether they pass again later (the commit broke
something that NASA went on to repair) or keep failing (the behaviour changed for good, and the test would have needed
an update), and whether NASA changed its own test file in that commit. Tests that fail on commits where NASA's tests
did not need to change are tests that cost more to keep. 28 of the 31 files have such a history here, 98 later
versions in all; `replay/` holds them.

**5. About 25 planted faults per file is a small sample.** `mutants_all/` holds every fault the same operators
produce, 3,213 in all. A finished run can be scored against them without asking the model again:

```sh
python3 bench/evaluate.py --rescore <tag> --faults mutants_all
python3 bench/analyze.py <tag> --faults mutants_all
```

`analyze.py` reports faults by kind, an interval for the difference from NASA, and the faults only one side detects.
It counts real bugs per fix as well as per file: one fix that touched three files is three entries in `realbugs/`.

**6. One generation per file says little about the next one.** Run the same files again under another tag and give
`analyze.py` both.

## Results already here

`bench/results/` has results from earlier runs, to compare against:

| Name | What it is |
|---|---|
| `nasa` | NASA's own tests |
| `nasa_replay` | NASA's tests of an earlier version of each file, run through the later versions |
| `sonnet55`, `sonnet55_real` | Claude Sonnet 5.5 |
| `opus55`, `opus55_real` | Claude Opus 5.5 (only 2 of the 12 larger files) |
| `qwen4`, `qwen4_real` | Qwen4 35B, run on a laptop (only 4 of the 12 larger files) |

Print any of them with `python3 bench/tabulate.py <name> ...`, or in more detail with
`python3 bench/analyze.py sonnet55+sonnet55_real`. No model has been run on the OSAL files yet.

All three models were given the reference prompt, so points 1 to 4 above apply to these numbers. Faults detected, in
the files where the model's tests pass:

| Run | Files passing | Sampled faults: model, NASA | All faults: model, NASA | Difference on all faults (95% interval) |
|---|---|---|---|---|
| Sonnet 5.5 | 21 of 22 | 93%, 68% | 90%, 67% | +23 points (+16 to +29) |
| Opus 5.5 | 12 of 12 | 96%, 75% | 95%, 78% | +16 points (+10 to +24) |
| Qwen4 35B | 9 of 13 | 84%, 69% | 83%, 69% | +13 points (+11 to +16) |

The lead is widest on deleted calls (Sonnet 97%, NASA 52%), the kind of fault a check on "which stubs were called and
how often" detects, and narrowest on changed operators (87%, 73%).

In the replay, NASA's earlier tests start to fail at 6 of the 98 later versions, and keep failing from there. NASA
changed its test file in all 6 of those commits, and 4 of them are bug fixes that are also in `realbugs/`: the earlier
tests had held the faulty behaviour to be correct. No model has been run through the replay, the defect runs or the two prompt variants yet.

These were produced on an arm64 machine with Ubuntu 24.04 and GCC 13.3.0. On different hardware, run
`python3 bench/evaluate.py --nasa` first to re-create NASA's baseline there.

## What is in this directory

| File | What it does |
|---|---|
| `setup.sh`, `build_tree.sh`, `Dockerfile` | one-time setup |
| `make_blank.py` | makes the copy of cFS the tool works in |
| `evaluate.py` | scores a tool's test files |
| `tabulate.py` | prints results as a table |
| `analyze.py` | compares runs with NASA's tests in more detail, and reports the defect runs |
| `replay.py` | replays a file's real history against tests written for an earlier version |
| `faults.py` | makes and checks the sets of planted faults |
| `scorer.py` | does the building, running and fault checks inside Docker |
| `run_models.py`, `run_tools.py` | the scripts that produced the earlier model results |
| `mutants/`, `mutants_all/` | the planted faults: a sample of about 25 per file, and all of them |
| `realbugs/` | the real bugs |
| `replay/` | earlier versions of the source files, and NASA's tests for the earliest of each |

## Things to keep in mind

- Catching planted faults shows a test checks behaviour closely. It does not prove the test would catch more real bugs.
- Some planted faults are not scored: those that make the source read an uninitialized variable, so their outcome
  changes from run to run, and those for which the compiler produces the same code as for the unchanged source, so
  no test could detect them. 45 of the 738 sampled faults are left out for one reason or the other, and 187 of all 3,213.
- The planted faults come from a small set of operators written for this evaluation (a changed operator, a deleted
  assignment, a deleted call), not from a general mutation tool.
- The tests are written against the fixed code. The real-bug step asks whether they would notice the bug coming back.
  The defect runs and the replay are the two measurements that do not have this limit.
- The replay moves only the file under test through history. The rest of the tree stays at the present version, so a
  file can go back only as far as its older versions still build and pass NASA's tests here: for many files that is
  January 2026. It follows the main line of each repository, so one step can hold several of NASA's commits.
- cFS, NASA's tests and NASA's fixes are public, and a model may have seen them in training. Nothing here controls
  for that.
- A model run is one generation per file. Results move from one generation to the next.
