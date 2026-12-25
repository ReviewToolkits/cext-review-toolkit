# Vendored `refcounts.dat`

Unmodified copies of CPython's `Doc/data/refcounts.dat`, one per supported
version. `sources.json` records the tag, commit and sha256 of each copy.
CPython is under the PSF license; see https://github.com/python/cpython/blob/main/LICENSE.

`../../ownership_rules.json` is generated from these files and
`../../ownership_overrides.json`:

```
python plugins/cext-review-toolkit/scripts/generate_ownership_rules.py          # rewrite
python plugins/cext-review-toolkit/scripts/generate_ownership_rules.py --check  # fail if out of date
```

## Refreshing

1. Download `Doc/data/refcounts.dat` at the new tag (or commit, for `main`)
   over the matching `<version>.dat`. Do not edit it by hand.
2. Update `ref`, `commit` and `sha256` in `sources.json`.
3. Run the generator. It stops if a file no longer parses; fix known problems
   in the upstream file with `name_corrections` in `ownership_overrides.json`,
   not by editing the vendored copy.
4. Commit the sources, the manifest and the regenerated `ownership_rules.json`
   together.
