# openwisp-firmware-upgrader (fork)

This repository is a fork of
[openwisp/openwisp-firmware-upgrader](https://github.com/openwisp/openwisp-firmware-upgrader). That project is called
upstream below. It is the Django app of OpenWISP that manages firmware images and upgrades devices.

Upstream's rules for agents apply in this fork too: @AGENTS.md

## Branches

- `master` is the same as upstream's `master`. Never commit to it in this fork.
- `tugyr` is the branch where the fork is developed. It consists of a release tag of upstream with the fork's commits
  on top of it. When upstream publishes a new release, rebase `tugyr` onto the new tag and force-push it.
- To offer a change to upstream, make a separate branch for it from upstream's `master`.

## Rules

- Write only generic code. The code must not mention or depend on one particular deployment, firmware or
  organization. If something differs between deployments, make it a setting. Every change must be one that could be
  offered to upstream.
- Write commit messages in upstream's format on every branch.
- When a feature needs documentation, write it the way upstream does: in `docs/`, in the same commit as the code.
- `plan/` is a scratch directory for notes and temporary files. Git ignores it.

## ⚠️ Always read files completely

Read every file in full before editing. If you read only part of a file, you
miss context, such as exports at the bottom or relationships across the file,
and that causes bugs. The Read tool returns at most 2,000 lines. For a larger
file, page through it with offset/limit until you have covered the whole file.
Never edit a file that you have read only in part.

## Error ownership

**Fix ALL errors.** Every error from typecheck, lint, or tests is yours to fix.
Do not skip an error, and do not excuse it as "pre-existing" or "not related to
my change". The only exception is when the user explicitly says that another
agent is causing specific errors in parallel.
