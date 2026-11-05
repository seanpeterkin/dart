# DART

**D**ashboards, **A**lerts & **R**ules → **T**erraform.

DART migrates Datadog dashboards, monitors and HTTP synthetic tests to Dash0 dashboards, check rules and synthetic checks, and writes a Terraform module (`dash0hq/dash0` provider) that manages them. Built for teams whose telemetry is OpenTelemetry.

Sentry is in preview: `dart migrate sentry` converts Sentry metric monitors (static and percent-change detectors) to check rules, uptime monitors to synthetic checks, and alert workflows to notification channels, and dashboards to Dash0 dashboards. Anomaly detectors, cron monitors, issue alerts and the actions Dash0 cannot route are listed in the report for manual follow-up. `GUIDE.md` has a Sentry section.

**Read `GUIDE.md` (or `GUIDE.pdf`) first.** It covers prerequisites, credentials, every command, the mapping file, what translates, and troubleshooting. For a less technical audience, `Dart-Visual-Guide-Datadog.html` explains a Datadog migration in diagrams (open it in a browser).

## Quick start

**Already migrated with an earlier version?** Add `--out dash0` to the commands below and run Terraform in `dash0/terraform`, where your state is; otherwise the new default `dash0/datadog/` starts an empty module and `terraform apply` creates every asset a second time.

```bash
git clone https://github.com/seanpeterkin/dart.git && cd dart
pip3 install -r requirements.txt
cp .env.example .env        # fill in Datadog and Dash0 credentials
./dart.sh migrate datadog --monitor-tags team:payments --validate
cd dash0/datadog/terraform && terraform init && terraform plan
```

Each source converts into its own folder, `dash0/<source>/` (here `dash0/datadog/`), with its own Terraform module. DART refuses to convert into a folder that holds another source's output, because the next `terraform apply` there would destroy that source's assets in Dash0.

## Contents

| Path | What it is |
| --- | --- |
| `dart/` | The CLI (Python 3.10+ recommended; 3.9 works, `requests` + `PyYAML`) |
| `dart.sh` | Wrapper; run it from any directory |
| `mapping.example.yaml` | Example overrides for tag, host-metric and APM name mappings |
| `.env.example` | Credential template |
| `GUIDE.md`, `GUIDE.pdf` | The user guide |

## Commands

| Command | Purpose |
| --- | --- |
| `export` | Save dashboards, monitors, synthetic tests and metric types from Datadog |
| `convert` | Write Dash0 YAML, the Terraform module and a migration report (`--validate` checks every query against Dash0 and test-runs each synthetic check) |
| `migrate` | `export` + `convert` in one run |
| `compare` | Evaluate each monitor and synthetic test in Datadog and Dash0 and print both results |

Each command takes the source tool to migrate from (`datadog` today). Run `./dart.sh <command> <source> --help` for all flags.

## How it is organised

The tool has two halves: a **source** reads one tool's assets, and a shared **writer** turns them into Dash0.

| Path | What it holds |
| --- | --- |
| `dart/sources/<source>/` | Everything about one tool: its API client, export, and the translation of its queries, dashboards, alerts and checks. `datadog`, and `sentry` (preview) |
| `dart/core/assets.py` | Builders for Dash0 dashboards, check rules and synthetic checks, including Dash0's rules (folder paths, evaluation intervals, rules created disabled when they need review) |
| `dart/core/logs.py`, `core/promql.py` | Log filters and PromQL escaping shared by every source |
| `dart/core/bundle.py` | Bundle rules shared by every export: `export.json`, ownership markers, the export lock, deterministic JSON |
| `dart/core/model.py` | The source/writer contract: `Asset`, `ConvertResult`, the report-entry schema (`check_result`) |
| `dart/core/writer.py` | Checks the contract, builds YAML with unique names, the Terraform module and the migration report in a staging directory, runs `--validate`, then publishes |
| `dart/cli.py` | `migrate`, `export`, `convert`, `compare`, each followed by the source |

### Adding a source

1. Create `dart/sources/<name>/__init__.py` with a `Source` subclass (see `sources/base.py`) and `SOURCE = YourSource()`.
2. Implement `export` (download into a bundle directory) and `convert` (read the bundle, return a `ConvertResult` of Dash0 documents built with `core.assets`). `compare` is optional.
   - Export writes JSON with `core.bundle.write_json`, takes `core.bundle.acquire_lock`, refuses a directory where `core.bundle.foreign_owner` names another source, keeps `core.bundle.marker(<name>)` in the bundle, and writes `export.json` (`{"version": 1, "source": "<name>", ...}`) last.
   - Each report entry follows `core.model.check_result`; a channel is `{"id", "display", "type", "target"}`. Set `SourceInfo.channels_from` to where channels are found (for example `alert workflows`).
3. Register it in `dart/sources/__init__.py`. The CLI picks it up as `migrate <name>`, `export <name>` and so on.
4. Add fixtures under `tests/fixtures/<name>/` and a golden test like `tests/test_golden.py`.

## Development

```bash
pip3 install -r requirements.txt -c constraints.txt
python3 -m unittest discover -s tests -v
```

`tests/test_golden.py` compares `convert` output for the bundles in `tests/fixtures/datadog*` with `tests/golden/`. After an intended output change, regenerate with `UPDATE_GOLDEN=1 python3 -m unittest discover -s tests`, review the diff, and describe it under `## Golden changes` in the pull request (CI requires that heading when `tests/golden/` changes). `UPDATE_GOLDEN=1` fails under CI.

Every push to `main` and every pull request runs the CI workflow. Its `All checks` job passes only when every gate passed, so it is the one status to wait for before merging:

| Gate | Checks |
| --- | --- |
| Unit tests | Python 3.10, 3.12 and 3.13, installed against `constraints.txt` |
| Lint | `ruff check --select F,E9,B,PLE` |
| Every query parses | `tests/tools/to_prom_rules.py` turns the goldens and a fresh convert into one rules file; `promtool check rules` parses every check rule and dashboard query |
| Convert is deterministic | `tests/tools/check_determinism.py`: three converts (two hash seeds, one shuffled bundle) must be byte-identical, for every directory under `tests/fixtures/` (so each must be a bundle with `export.json` or legacy files) |
| Generated Terraform validates | `terraform fmt -check` and `terraform validate` on the smoke convert and every golden module |
| Guide PDF is current | `tests/tools/check_guide_pdf.py`: the hash stamped into `GUIDE.pdf` matches `GUIDE.md` |
| Pull request hygiene | No `.claude/`, `CLAUDE.md`, `.env`, `*.tfvars`, state, `dash0/` or `*-export/` in the diff; a `## Golden changes` section when goldens change; conventional PR title (advisory) |
| Security | gitleaks over the full history, bandit, pip-audit of `constraints.txt` (also weekly on its own) |

`GUIDE.pdf` is built from `GUIDE.md` with `pip install -r tools/requirements-docs.txt && python tools/build_guide_pdf.py` (headless Chrome or Chromium; set `CHROME` if it is not found). The build stamps the hash of `GUIDE.md` into the PDF, and CI fails when `GUIDE.md` changes without a rebuilt PDF.

A coverage report for the changed lines (diff-cover, 90%) runs on pull requests as advice and does not block. The test suite also checks itself: every test must assert something (`tests/test_meta.py`).

Dependabot opens weekly pull requests for Python dependencies and GitHub Actions versions.
