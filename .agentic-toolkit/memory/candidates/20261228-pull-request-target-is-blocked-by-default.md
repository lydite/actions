---
about: ".github/workflows/lydite-clearance.yml"
saw:
  - "a pull_request_target run in lydite/lydite that ended as startup_failure with no jobs"
---

GitHub blocks `pull_request_target` by default in public repositories. A run ends as `startup_failure`
with no jobs, and only an Actions event policy added by an admin allows it. `issue_comment` is not
blocked, runs the default branch's workflow and holds a token that can write, so `lydite-clearance.yml`
decides a fork's referral when a maintainer comments.
