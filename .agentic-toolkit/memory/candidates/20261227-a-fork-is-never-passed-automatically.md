---
about: ".github/workflows/lydite-fork-publish.yml"
saw:
  - "the header, the hold job and the status step"
---

`lydite-fork-publish.yml` never posts a pass. A pass is a commit status, so one measured for the default
branch also shows on any branch the fork opens the commit into, and something would have to withdraw it.
A withdrawal can always be stopped: a `concurrency` group belongs to the repository and a fork's
`pull_request` run executes the workflow files the fork wrote, so it can hold the group, use up the
repository's `GITHUB_TOKEN` quota or fill its runners. A status that starts pending and that only a
maintainer passes fails closed in all three cases.
