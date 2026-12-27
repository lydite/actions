# Architecture

Read this before adding an action or a workflow, or moving work between them. Usage is in the
[README](../README.md). ADR numbers refer to the decision records in
[lydite/lydite](https://github.com/lydite/lydite/tree/main/docs/adr).

## Overview

This repository is how `lydite` runs in GitHub Actions. Each composite action wraps one `lydite` command,
and the reusable workflows join the actions into the jobs a consumer calls. What a check means, and what
a comment says, is decided in the `lydite` binary; this repository decides which job runs a command, with
which token, and how reports travel between jobs. The one exception is a fork's comment:
`lydite-fork-publish.yml` adds the row that says a section is the fork's own claim, and rewrites a held
pass as a referral. So it depends on the keys of a report document and on the label of the `referral` row.

It is a repository apart from `lydite/lydite` because GitHub checks out the whole repository behind a
`uses:` on every consumer job, and because the version a consumer pins here is that of the actions'
inputs, not of the binary (ADR 0010).

## Code map

| Where | Purpose | Token it needs |
|---|---|---|
| `setup/` | downloads a `lydite` release and puts it on `PATH` | none beyond read |
| `review/` | publishes the `lydite/referral` status | `statuses: write` |
| `scan/`, `plan/` | run the scanners; group the components into shards | read |
| `test/`, `mutation/` | run a shard's suites, which is the consumer's own code | read |
| `merge/`, `mutation-merge/` | fold the shards' reports and decide whether they are complete | read |
| `record/` | pushes the folded measurements to the `lydite` branch | `contents: write` |
| `publish/` | posts the standing comment and the review threads | `id-token: write`, or `pull-requests: write` without a relay |
| `.github/actions/fold/fold.sh` | the fold shared by `merge`, `mutation-merge` and `record` | its caller's |

The reusable workflows are in `.github/workflows/`:

- `lydite.yml`: everything `lydite` says about a pull request, in one run.
- `lydite-baseline.yml`: measures a merged commit and records its baseline.
- `lydite-clearance.yml`: answers a `/lydite` comment.
- `lydite-referral-publish.yml`: publishes the referral from a comparison another job made.
- `lydite-fork-publish.yml`: publishes for a fork's pull request, whose own run cannot write. It runs on
  `workflow_run`, once that run completes, and on `pull_request_target`, to make `lydite/referral` pending
  on every commit a fork brings to a base until it is measured or cleared.

The other files there are this repository's own CI and release. The headers of
`ci-orchestration.yml`, `gt-sync.yml` and `dependabot-auto-merge.yml` say that `gt` manages them from
`.gt-repo.yaml`.

```mermaid
flowchart LR
  plan --> test[test, one job per shard] --> merge --> publish
  plan --> mutation[mutation, one job per shard] --> mm[mutation-merge] --> publish
  evidence --> referral --> publish
  scan --> publish
```

## Invariants

- **Invariant:** a job that runs the consumer's code holds no token that can write and cannot mint an OIDC
  token. (ADRs 0025 and 0057)
- **Invariant:** only `record` pushes to the `lydite` branch, and it runs nothing from the repository: no
  suite, no `setup` or `teardown` command, no compose service. (ADR 0025)
- **Invariant:** `lydite.yml` records no baseline. Recording happens after a merge, in
  `lydite-baseline.yml`. (ADR 0025)
- **Invariant:** `lydite-referral-publish.yml` and `lydite-clearance.yml` stay separate files. The relay
  recognises a job by its workflow file, so a job that runs the change's code never shares a file with
  one that may write a gated status through it. (ADR 0051)
- **Invariant:** `lydite.yml` posts nothing for a fork's pull request, and `lydite-fork-publish.yml` takes
  no verdict, evidence, pull request number or commit from the fork's artifacts.
- **Invariant:** a composite action never reaches another action of this repository through `uses:`. Shared
  code is a script called through `github.action_path`, so it comes from the ref the consumer pinned.
  (the header of `fold.sh`)
- **Invariant:** a reusable workflow refers to these actions as `lydite/actions/<name>@v1`, never by a
  relative path, which would resolve in the consumer's checkout. (the header of `lydite.yml`)
- **Invariant:** a shard reports only the components it was given, and only a fold decides whether every
  component was covered. (ADR 0026)
- **Invariant:** a release is the merge of the release pull request `toleo` opens on `main`; no workflow
  releases because a tag was pushed. `.github/workflows/release.yml` does not meet this yet:
  [#42](https://github.com/lydite/actions/issues/42).
- **Invariant:** `publish` decides nothing about its content: the comment's marker comes from the rendered
  file, and the review-thread changes from `lydite threads`. (the header of `publish/action.yml`)

## Boundaries

The actions meet the outside at `lydite`'s GitHub releases (`setup`), the GitHub API (`review`, `publish`,
the clearance and referral workflows), the relay a consumer names, the Actions cache and artifact stores,
and, through `lydite` itself, whatever its scanners and the consumer's suites reach. Who is trusted at
each is in the [threat model](THREAT_MODEL.md).

## Cross-cutting concerns

- **Artifact names are an interface.** `publish` reads every `lydite-reports-*` artifact as a section of
  the comment. A shard uses `lydite-shard-*` or `lydite-mutation-shard-*`, and a baseline's scan
  `lydite-scan-*`, so it is never published as a section. The `evidence` job's `lydite-dependency-*` is
  downloaded by ID, because a job that runs the change's code can upload an artifact of any name.
- **Which documents a fold reads** is the `DOC_NAMES` list its action passes to `fold.sh`. A document
  missing from the list is dropped without an error.
- **Exit codes are answers.** A referral is not a failure, so `review/action.yml` passes the codes that
  carry a verdict and fails on any other. `1` is both a verdict and any error, so it passes only when the
  run wrote `review.json`.
- **The relay's answers** sort into a silent fallback, a fallback with a warning, and a failed step
  (ADR 0037).
- **Nothing is inferred from the event.** `lydite` does not guess whether it runs on a pull request; the
  workflow passes `affected`, `diff-base` and `base-branch`.
- **Testing**: `.github/workflows/ci-test.yml` lints the workflows, runs `shellcheck` on the scripts under
  `.github/actions/` and checks the shape of each `action.yml`. `.github/tests/` runs the shell of the
  steps a fork's pull request depends on, with `gh` and `lydite` stubbed. Nothing here runs an action whole,
  and the shell inside an `action.yml` is not linted.

## What this is not

- Not where a check, a threshold or a comment's wording lives: that is `lydite/lydite`, except for the two
  rows of a fork's comment that the overview names.
- Not where the relay lives: it is a service `lydite/lydite` holds.
