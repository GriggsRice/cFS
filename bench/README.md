# Unit-test evaluation for cFS

This directory checks how good a tool is at writing unit tests, using NASA's cFS flight software as the test bed.

The idea is simple: NASA's engineers already wrote unit tests for this code. Remove those tests for 31 source files,
have a tool write new ones from scratch, and compare the tool's tests with NASA's.

Nothing in cFS itself is changed. This branch only adds `bench/`.

## How a test file is judged

Each test file the tool writes is:

1. **Built** against the real source code.
2. **Run.** Every check has to pass.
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

## Results already here

`bench/results/` has results from earlier runs, to compare against:

| Name | What it is |
|---|---|
| `nasa` | NASA's own tests |
| `sonnet55`, `sonnet55_real` | Claude Sonnet 5.5 |
| `opus55`, `opus55_real` | Claude Opus 5.5 (only 2 of the 12 larger files) |
| `qwen4`, `qwen4_real` | Qwen4 35B, run on a laptop (only 4 of the 12 larger files) |

Print any of them with `python3 bench/tabulate.py <name> ...`. No model has been run on the OSAL files yet.

These were produced on an arm64 machine with Ubuntu 24.04 and GCC 13.3.0. On different hardware, run
`python3 bench/evaluate.py --nasa` first to re-create NASA's baseline there.

## What is in this directory

| File | What it does |
|---|---|
| `setup.sh`, `build_tree.sh`, `Dockerfile` | one-time setup |
| `make_blank.py` | makes the copy of cFS the tool works in |
| `evaluate.py` | scores a tool's test files |
| `tabulate.py` | prints results as a table |
| `scorer.py` | does the building, running and fault checks inside Docker |
| `run_models.py`, `run_tools.py` | the scripts that produced the earlier model results |
| `mutants/` | the planted faults |
| `realbugs/` | the real bugs |

## Things to keep in mind

- Catching planted faults shows a test checks behaviour closely. It does not prove the test would catch more real bugs.
- 30 of the 738 planted faults are skipped, because their outcome changes from run to run.
- The tests are written against the fixed code. The real-bug step asks whether they would notice the bug coming back.
