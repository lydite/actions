---
about: ".github/workflows/ci-test.yml, .github/workflows/lydite-fork-publish.yml"
saw:
  - "the actionlint_flags input, and the concurrency blocks of hold and fork-publish"
---

By default a concurrency group keeps one waiting job, and a newer one cancels it, even with
`cancel-in-progress: false`. `queue: max` keeps up to 100 waiting jobs in order, which is why both jobs of
`lydite-fork-publish.yml` set it: a cancelled `hold` leaves a pass standing on a branch nobody measured.

actionlint 1.7.12 does not know the key and reports `unexpected key "queue"`, so `ci-test.yml` passes an
`-ignore` for that one message. `queue: max` together with `cancel-in-progress: true` is a workflow error.
