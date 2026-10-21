# dd2dash0

Migrates Datadog dashboards and monitors to Dash0 dashboards and check rules, and writes a Terraform module (`dash0hq/dash0` provider) that manages them. Built for teams whose telemetry is OpenTelemetry.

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
| `dd2dash0/` | The CLI (Python 3.9+, `requests` + `PyYAML`) |
| `dd2dash0.sh` | Wrapper; run it from any directory |
| `mapping.example.yaml` | Example overrides for tag, host-metric and APM name mappings |
| `.env.example` | Credential template |
| `GUIDE.md`, `GUIDE.pdf` | The user guide |

## Commands

| Command | Purpose |
| --- | --- |
| `export` | Save dashboards, monitors and metric types from Datadog |
| `convert` | Write Dash0 YAML, the Terraform module and a migration report (`--validate` checks every query against Dash0) |
| `migrate` | `export` + `convert` in one run |
| `compare` | Evaluate each monitor in Datadog and its check rule in Dash0 and print both values |

Run `./dd2dash0.sh <command> --help` for all flags.
