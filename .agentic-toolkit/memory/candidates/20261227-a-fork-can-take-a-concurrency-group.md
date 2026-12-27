---
about: ".github/workflows/lydite-fork-publish.yml"
saw:
  - "the comment on the hold job, and the round loop in its step"
---

A `concurrency` group belongs to the repository, not to a workflow. A `pull_request` run from a fork
executes the workflow files the fork wrote, in the base repository, so it can name the same group and hold
it or cancel what waits in it. A job that protects something, as `hold` does by withdrawing a pass, must
not wait for a group whose name a fork can work out.

So `hold` and `fork-publish` take no lock. Each reads the statuses or the open pull requests again after it
posts, and corrects what the other one changed in between.
