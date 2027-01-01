# Contributing to KiSpice

Thank you for helping improve KiSpice. Keep changes small, clear and tested.

## Set up

You need Python 3.9 or later and no extra Python package. For simulation tests,
install KiCad 9.0.1 or later (on Debian/Ubuntu, also `sudo apt install ngspice`).
Page tests need Node.js, Chrome or Chromium, and `puppeteer-core`
(`npm install --no-save puppeteer-core`).

```sh
git clone https://github.com/Hydr0neFN/KiSpice
cd KiSpice
python3 -m kispice doctor
```

## Run the tests

```sh
python3 tests/run.py                      # all, in parallel. Or: python3 tests/run.py test_deck
for f in tests/ui/*.mjs; do node "$f" || exit 1; done
```

Tests that need KiCad skip themselves when KiCad is not installed. Run the layer
and feature tests after moving code or adding a route:

```sh
python3 -m unittest tests.test_layers tests.test_features
```

## Layers

KiSpice is split into ordered layers: each module imports only from its own
layer and the layers above it, with no cycles. `tests/test_layers.py` checks
this rule against the table in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#layers).

## Add a feature

1. Put the project work in `kispice/sim/`, without the server or the session.
2. Add one module in `kispice/features/` with `ROUTES`, `add_commands` and, if
   it keeps session state, a class for `session.part()`.
3. Add the module name to `FEATURES` in `kispice/features/__init__.py`.
4. Document any new HTTP routes in [docs/API.md](docs/API.md).
5. For a tab on the page, add it to `kispice/web/js/tabs.js` and create
   `kispice/web/js/NAME.js` exporting `init(root)`. See [docs/PAGE.md](docs/PAGE.md).

## Turn a report into a test

Before adding a user report, read it and check that it contains no private data
and no third-party model text you may not publish.

```sh
python3 tests/from_report.py REPORT.zip NAME
python3 -m unittest tests.test_reports
```

`from_report.py` unpacks the zip into `tests/reports/NAME/`. It accepts only
the names that `report.build()` writes (at most 500 entries, no hidden names,
colons, control characters, Windows device names or duplicate case-insensitive
names), refuses absolute paths, `..`, links and archives over 20 MB unpacked,
and refuses reports whose `deck.cir` or `bench.json` omits models. If models
are missing, ask for a report made with `--files` or `--models`.

## Release a version

1. Set the version in `kispice/__init__.py`, `docs/API.md` and `.github/ISSUE_TEMPLATE/bug.yml`.
2. Add the version to [CHANGELOG.md](CHANGELOG.md), and to the section **Versions** in `README.md` and `README.zh-TW.md`: the table and the sentence above it. Mark a new function in the list **What it does** with "new in X.Y".
3. Merge, and wait until the tests of `main` pass.
4. Run `python3 plugin/build.py` in a clean checkout of this commit.
5. Make a GitHub release with the zip as `KiSpice-kicad.zip`, and the folders of `examples` as `KiSpice-examples.zip`: the README links to these names. The tag is `vX.Y.Z`. A test version is a pre-release with the tag `vX.Y.Z-beta.N`: rename its zip to `KiSpice-X.Y.Z-beta.N-kicad.zip`.

## Licence

Contributions are licensed under the [Apache License 2.0](LICENSE). By opening
a pull request, you agree that your contribution follows this licence.
