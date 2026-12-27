# Threat model

Read this before writing, reviewing or triaging a change to an action, a workflow or a script here. To
report a vulnerability, see [SECURITY.md](../SECURITY.md).

ADR numbers refer to the decision records in
[lydite/lydite](https://github.com/lydite/lydite/tree/main/docs/adr).

## What this is and where it runs

Composite actions and reusable workflows that install and run `lydite` in other repositories' GitHub
Actions jobs. The code here runs on the consumer's runner, with the token of the consumer's job, usually
on a pull request. Nothing here is deployed and nothing listens on a network.

## What we protect

1. The tag consumers pin, `v1`: moving it changes what runs in every consumer's jobs
   (`.github/workflows/release.yml`).
2. The write grants consumers give these workflows: `contents`, `statuses` and `pull-requests`.
3. The `lydite/referral` and `lydite/clearance` statuses, which say whether a change may merge without a
   person reading it.
4. The baseline on a consumer's `lydite` branch, which every later change is compared with.
5. A consumer's Semgrep token, passed to `scan/action.yml`.
6. The GitHub App key this repository's own Dependabot merges use
   (`.github/workflows/dependabot-auto-merge.yml`).

## Who is trusted

- **This repository's maintainers**, with what merges here and what is released.
- **The operator**: whoever runs or configures these workflows in a consumer's repository, with the inputs
  and grants they pass.
- **People with write access to a consumer's repository**, to clear a referral on it. `lydite` reads the
  permission from GitHub, never from the comment (ADR 0015).
- **The relay a consumer names**, to post as the lydite App on that consumer's pull requests (ADR 0022).
- **The owner's own tools**, such as `lydite`, `gt`, `toleo` and `agentic-toolkit`.

Pull request content, forks, issue text and anything fetched from the network are not trusted. Trust in a
party does not extend to the content of a change under review: that is untrusted whoever wrote it.

## Untrusted input

| Input | Enters at | Before it is used |
|---|---|---|
| A pull request's code: its suites, build scripts and `setup` or `teardown` commands | `test/action.yml`, `mutation/action.yml` | runs only in a job with `contents: read` and no `id-token: write` |
| A pull request's declaration, `.lydite/components.yml` | `plan/action.yml` | the shard matrix is written to `GITHUB_OUTPUT` between delimiters generated for that run |
| A pull request's tree in a job that can write a status | `review/action.yml`, `.github/workflows/lydite-clearance.yml`, `.github/workflows/lydite-referral-publish.yml`, `.github/workflows/lydite-fork-publish.yml` | read, never built or executed; `lydite` refuses a comparison that would build it |
| A fork's report artifacts | `.github/workflows/lydite-fork-publish.yml` | only the scan, test and mutation documents are read, each confined to its own section of the comment; none reaches the referral, which is computed from the diff and the base commit's exemptions |
| Any comment starting with `/lydite` | `.github/workflows/lydite-clearance.yml` | started by `issue_comment`, so the workflow comes from the default branch; the text stays in the event file and never enters a script |
| Rendered comment text, which quotes the change's own source | `publish/action.yml` | sent from a file or as JSON built by `jq`, never spliced into a command |
| Input values and event fields | every `run:` body | passed through `env:` and quoted, never as an expression inside the script |
| A downloaded `lydite` binary | `setup/action.yml` | its release signature and its checksum must be verified before it runs |

## Secrets

A stored secret is allowed only through a GitHub environment, and only when that environment is protected
to the `main` branch. The `GITHUB_TOKEN` of a job is not a stored secret: a job gets only the permissions
it needs.

## Logs and reports

- Opaque internal IDs may be logged. Every method or input that takes an ID assumes it receives an opaque
  one, so it is safe to log; passing an email address, a name or another contact detail as an ID is the
  caller's error.
- Request or user objects may be logged only when redacted.
- Credentials, session and reset tokens and contact details, email addresses included, are never logged.
- IP addresses are allowed in server logs and audit records.

## Mechanisms to reuse

- **Installing `lydite`**: `setup/action.yml`. Do not pipe the release's `install.sh` into a shell: it is
  not listed in `checksums.txt`.
- **Posting as lydite**: the Actions OIDC token with the relay's own origin as its audience, as in
  `publish/action.yml`. The job sends no repository name; the relay takes it from the signed claim.
- **Forwarding a caller's value to `fold.sh`**: a variable of its own, as `BRANCH` is.
  `EXTRA_ARGS` and `COMMAND` are split on spaces, so they hold only literals written in this repository.
- **A multi-line output**: a delimiter from `openssl rand`, as in `plan/action.yml`.

## Accepted risks

| Risk | Why it is accepted | Holds as long as |
|---|---|---|
| A pull request can fake its own coverage and mutation reports, because the job that runs its code writes them | the reports describe that pull request only | that job has no write token, and results from a pull request never become a baseline |
| A fork can fake the scan, test and mutation sections of its comment and the review threads, posted as `github-actions[bot]`; each section, and the message in each thread, is labelled as the fork's own | it controls the workflow that writes those reports and the code its suites run, and either can forge them. Only a workflow edit is referred on that ground. The risk is accepted because none of the three reaches the `lydite/referral` status or the referral section | the `lydite/referral` status and the referral section are computed without them |
| The owner's own tools run at moving versions, `@v1` of these actions included | they have the same owner as this repository | the owner stays the same, and every third-party action or download is pinned |
| Dependabot's minor and patch updates merge without a person reading them | the waiting period gives a bad release time to surface | the waiting period and passing checks stay, and a major update needs a person |
| `setup` installs the newest `lydite` by default, so a bad release reaches every consumer on its next run | a scanner that goes stale silently is worse, and a consumer can pin `lydite-version` (ADR 0010) | the `lydite` release is built and tested before it is published |
| `record` checks no number it is given | it runs nothing from the repository, so it has nothing to check them with (ADR 0025) | it runs only on a tree that has already merged |
| Whoever holds a maintainer's token can clear a referral, an agent included | a comment cannot tell the two apart (ADRs 0013 and 0052) | clearing takes write access |
| With no relay, or one that is down, the comment is posted as `github-actions[bot]` | a relay outage must not fail a consumer's pull request (ADR 0037) | a refusal that would repeat on every run fails the step; the one exception is a `403` on review threads |
| Once added, a dependency is trusted in every job, its install scripts included, even where a job publishes or signs | adding a dependency means vetting it | it was vetted when it was added |

## Judging a finding

1. Does the attacker it needs already hold a trusted position above, without going through a change
   under review? Then it is a correctness bug at most, not a vulnerability.
2. Does untrusted input reach something it can harm, without the handling stated above? Then it is a
   vulnerability.
3. Is its whole harm an accepted risk, under the stated condition? Then it is settled.
4. Is it not covered here? Say so, and judge it on its own.
