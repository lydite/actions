---
about: ".github/workflows/lydite-fork-publish.yml, .github/workflows/lydite-clearance.yml"
saw:
  - "the hold and fork-publish jobs, and lydite's source/cli/internal/clearance/decide.go"
---

`lydite/referral` is a commit status, so every pull request open at one commit shows the same one,
whatever its base. Nothing on a status says which base it was measured against, and a clearance writes
`success` in the same context as a measurement. Any rule in `lydite-fork-publish.yml` that treats a
status as belonging to one pull request leaks a verdict, or a block, onto another one at that commit.

`lydite clearance` clears only a commit whose `lydite/referral` stands at `pending`. It refuses a commit
with no status (`no-status`) and one at `failure`, the isolation gate. So a job that posts nothing, or
that leaves a `failure` on a commit it should not block, leaves a pull request nobody can clear.
