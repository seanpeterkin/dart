## What and why

Fixes #

## Golden changes

<!-- Required when tests/golden/ changes (CI checks for this heading): what changed in the output and why. Delete the section otherwise. -->

## Checklist

- [ ] The golden diff is reviewed, and every status change in the reports is intended
- [ ] README, GUIDE.md (and GUIDE.pdf) describe the new behaviour
- [ ] No tooling files (`.claude/`, `CLAUDE.md`), secrets, `*.tfvars`, state or generated `dash0/` / `*-export/` output
- [ ] Every acceptance criterion of the linked issue is ticked
- [ ] CI is green before merging (`gh pr checks N --watch --fail-fast && gh pr merge N`)
