# Scanner benchmark

A small set of labelled C examples that measures how well the core scanners
find real bugs and avoid false alarms. It covers the refcount
(`scan_refcounts`), error-path (`scan_error_paths`) and NULL-safety
(`scan_null_checks`) scanners.

```bash
python tests/benchmark/run_benchmark.py                    # check against the baseline
python tests/benchmark/run_benchmark.py --update-baseline  # record the current results
```

The same check runs inside `python -m unittest discover -s tests`
(`tests/test_benchmark.py`), so CI runs it with the rest of the tests.

## How results are scored

Cases live in `cases/<scanner>/*.c`, one directory per scanner (the directory
name is the scanner module without `scan_`). Each file holds several small
functions. A function that contains a real bug marks the line the scanner is
expected to report:

```c
        return NULL;  /* expect: potential_leak_on_error var=first */
```

- A finding that matches a marker (same line, same type, and the same
  variable when `var=` is given) is a **true positive**.
- A finding with no marker is a **false positive**.
- A marker with no finding is a **missed** bug.

Labels follow what a reviewer would say about the C code, not what a scanner
prints today. Name functions `buggy_*`, `fixed_*` (the same function with the
bug repaired) or `correct_*` (code that was never wrong).

## Which line a finding points at

The marker goes on the line the scanner reports, so the rule per finding type
is part of the label:

| Finding type | Reported line |
|---|---|
| `potential_leak` | the call that acquires the reference |
| `potential_leak_on_error` | the `return` that leaves without releasing |
| `borrowed_ref_across_call` | the call that borrows the reference, not the later use |
| `stolen_ref_not_nulled` | the `Py_DECREF` after the reference was stolen |
| `stolen_ref_double_free` | the `PyList_SetItem` / `PyTuple_SetItem` call |
| `missing_null_check`, `unchecked_alloc`, `unchecked_pyarg_parse` | the call whose result is not checked |
| `return_without_exception` | the `return` |
| `deref_before_check` | the dereference |
| `deref_macro_on_unchecked` | the line with the macro that dereferences |

When a scanner changes the line it reports for a type, change this table and
the markers together.

## Baseline

`baseline.json` depends on how the tree-sitter grammars parse the cases, so CI
installs them at the versions in `constraints.txt`; install with
`pip install -c constraints.txt tree-sitter tree-sitter-c tree-sitter-cpp` to
match it, and bump the pins deliberately.

`baseline.json` lists every known false positive and miss as
`case::function::finding type::variable`, with no line number so editing a
case does not invalidate it. The check fails when:

- a false positive or miss appears that is not in the baseline (a regression),
- a baseline entry no longer occurs (an improvement that has not been
  recorded). Run `--update-baseline` and commit the new `baseline.json`; the
  diff then shows exactly what the change fixed.

Entries on `correct_*` and `fixed_*` functions are false positives to remove;
entries for `buggy_*` functions are misses to fix. They are listed on purpose,
so a change that improves a scanner has numbers to show.

## Adding a case

1. Add a function to a file in `cases/<scanner>/`, or a new `.c` file there.
   It must compile against `Python.h`.
2. Put an `expect:` marker on each line the scanner should report.
3. Run the benchmark. Add a `fixed_*` or `correct_*` twin for each bug.
4. Record new known problems with `--update-baseline`, and check that each new
   entry really is a scanner limitation and not a wrong label.

Do not write the words the scanners treat as suppression keywords in case
comments (for example "intentional", "expected", "checked:"). Such a comment
hides findings from the scanner, so the benchmark rejects it.
