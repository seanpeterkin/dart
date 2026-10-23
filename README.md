# dd2dash0

Migrates Datadog dashboards, monitors and HTTP synthetic tests to Dash0 dashboards, check rules and synthetic checks, and writes a Terraform module (`dash0hq/dash0` provider) that manages them. Built for teams whose telemetry is OpenTelemetry.

**Read `GUIDE.md` (or `GUIDE.pdf`) first.** It covers prerequisites, credentials, every command, the mapping file, what translates, and troubleshooting.

## Quick start

```bash
git clone https://github.com/seanpeterkin/migration-tool.git && cd migration-tool
pip3 install -r requirements.txt
cp .env.example .env        # fill in Datadog and Dash0 credentials
./dd2dash0.sh migrate --out dash0 --monitor-tags team:payments --validate
cd dash0/terraform && terraform init && terraform plan
```

## Contents

| Path | What it is |
| --- | --- |
| `dd2dash0/` | The CLI (Python 3.10+ recommended; 3.9 works, `requests` + `PyYAML`) |
| `dd2dash0.sh` | Wrapper; run it from any directory |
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

Run `./dd2dash0.sh <command> --help` for all flags.

## Development

```bash
pip3 install -r requirements.txt
python3 -m unittest discover -s tests -v
```

`tests/test_golden.py` compares `convert` output for the bundles in `tests/fixtures/datadog*` with `tests/golden/`. After an intended output change, regenerate with `UPDATE_GOLDEN=1 python3 -m unittest discover -s tests` and review the diff.

Every push and pull request runs two GitHub Actions workflows:

| Workflow | Checks |
| --- | --- |
| CI | Unit tests on Python 3.9, 3.11 and 3.13; converts `tests/fixtures/smoke` and runs `terraform fmt -check` and `terraform validate` on the generated module |
| Security | gitleaks secret scan over the full git history, bandit static analysis, pip-audit dependency audit (also weekly) |

Dependabot opens weekly pull requests for Python dependencies and GitHub Actions versions.
