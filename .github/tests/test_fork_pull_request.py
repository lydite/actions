"""Runs the shell of the steps a fork's pull request depends on, with stubs for `gh` and `lydite`.

The scripts are read out of the YAML that ships, so what is tested is what a consumer runs.
"""

import json
import os
import pathlib
import re
import subprocess
import tempfile
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
FORK_WORKFLOW = ".github/workflows/lydite-fork-publish.yml"
HEAD = "a" * 40


def load(path):
    return yaml.safe_load((ROOT / path).read_text())


def action_steps(path):
    return load(path)["runs"]["steps"]


def job(path, name):
    return load(path)["jobs"][name]


def by_id(steps, step_id):
    return next(step for step in steps if step.get("id") == step_id)


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)
        self.bin = self.tmp / "bin"
        self.temp = self.tmp / "runner-temp"
        self.work = self.tmp / "work"
        self.output = self.tmp / "output"
        self.summary = self.tmp / "summary"
        self.calls = self.tmp / "calls"
        for directory in (self.bin, self.temp, self.work):
            directory.mkdir()
        for file in (self.output, self.summary, self.calls):
            file.touch()

    def stub(self, name, body):
        path = self.bin / name
        path.write_text(f'#!/usr/bin/env bash\necho "{name} $*" >> "{self.calls}"\n{body}\n')
        path.chmod(0o755)

    def run_step(self, step, **env):
        """Runs a step as the runner does: bash -e, with only the variables the step declares."""
        undeclared = set(env) - set(step.get("env", {}))
        self.assertFalse(undeclared, f"the step declares no {undeclared}")
        return subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],
            cwd=self.work,
            env={
                "PATH": f"{self.bin}:{os.environ['PATH']}",
                "RUNNER_TEMP": str(self.temp),
                "GITHUB_OUTPUT": str(self.output),
                "GITHUB_STEP_SUMMARY": str(self.summary),
                **dict.fromkeys(step.get("env", {}), ""),
                **env,
            },
            capture_output=True,
            text=True,
        )

    def outputs(self):
        return dict(line.split("=", 1) for line in self.output.read_text().splitlines())


class Review(Case):
    REPORT = 'mkdir -p .lydite-reports; echo "{}" > .lydite-reports/review.json; '

    def review(self, body, **env):
        self.stub("lydite", body)
        return self.run_step(action_steps("review/action.yml")[0], DIR=".", PUBLISH="true", **env)

    def test_a_verdict_does_not_fail_the_job(self):
        for code in (0, 1, 2, 4):
            with self.subTest(code=code):
                self.assertEqual(self.review(f"{self.REPORT} exit {code}").returncode, 0)

    def test_an_error_that_shares_the_gates_exit_code_fails_the_job(self):
        self.assertNotEqual(self.review("echo 'publishing: 403' >&2; exit 1").returncode, 0)

    def test_a_report_the_checkout_carries_is_not_a_verdict(self):
        reports = self.work / ".lydite-reports"
        reports.mkdir()
        target = self.temp / "lydite"
        target.write_text("binary")
        (reports / "review.json").symlink_to(target)
        self.assertNotEqual(self.review("exit 1").returncode, 0)
        self.assertEqual(self.review(f"{self.REPORT} exit 0").returncode, 0)
        self.assertEqual(target.read_text(), "binary")

    def test_a_report_directory_the_checkout_links_elsewhere_is_not_written_through(self):
        target = self.temp / "elsewhere"
        target.mkdir()
        (target / "review.json").write_text("theirs")
        reports = self.work / ".lydite-reports"
        reports.symlink_to(target)
        self.assertEqual(self.review(f"{self.REPORT} exit 0").returncode, 0)
        self.assertFalse(reports.is_symlink())
        self.assertEqual((target / "review.json").read_text(), "theirs")

    def test_links_inside_the_report_directory_are_not_uploaded(self):
        target = self.temp / "elsewhere"
        target.mkdir()
        (target / "secret").write_text("theirs")
        reports = self.work / ".lydite-reports"
        (reports / "scan").mkdir(parents=True)
        (reports / "scan.json").write_text("ours")
        links = (reports / "linked", reports / "scan" / "linked")
        for link in links:
            link.symlink_to(target)
        self.assertEqual(self.review(f"{self.REPORT} exit 0").returncode, 0)
        self.assertFalse(any(link.is_symlink() for link in links))
        self.assertEqual((target / "secret").read_text(), "theirs")
        self.assertEqual((reports / "scan.json").read_text(), "ours")

    def test_a_status_is_rendered_from_the_event_given(self):
        self.review(self.REPORT, STATUS_OUT="/s.json", EVENT="/e.json")
        self.assertIn("--publish --status-out /s.json --event /e.json", self.calls.read_text())


class ReferralPublish(Case):
    DOCUMENT = 'echo "{}" > "${RUNNER_TEMP}/lydite-status.json"; '

    def steps(self):
        return job(".github/workflows/lydite-referral-publish.yml", "referral-publish")["steps"]

    def render(self, body):
        self.stub("lydite", body)
        step = next(s for s in self.steps() if s.get("name") == "render the referral verdict")
        return self.run_step(step, DIR=".")

    def test_a_verdict_does_not_fail_the_job(self):
        for code in (0, 1, 2, 4):
            with self.subTest(code=code):
                self.assertEqual(self.render(f"{self.DOCUMENT} exit {code}").returncode, 0)

    def test_an_error_fails_the_job(self):
        self.assertNotEqual(self.render("exit 1").returncode, 0)
        self.assertNotEqual(self.render(f"{self.DOCUMENT} exit 3").returncode, 0)

    def test_every_artifact_is_unpacked_into_its_own_directory_outside_the_checkout(self):
        paths = [s["with"]["path"] for s in self.steps() if "download-artifact@" in s.get("uses", "")]
        self.assertTrue(paths)
        for path in paths:
            # `lydite-bin` is where the setup action installs the binary.
            self.assertRegex(path, r"^\$\{\{ runner\.temp \}\}/(?!lydite-bin$)[a-z][a-z-]*$")
        self.assertEqual(len(set(paths)), len(paths))

    def test_a_scan_report_the_checkout_commits_is_not_evidence(self):
        report = self.work / "scan-report" / "scan.json"
        report.parent.mkdir()
        report.write_text("{}")
        self.assertEqual(self.render(self.DOCUMENT).returncode, 0)
        self.assertNotIn("--reports", self.calls.read_text())

    def test_evidence_is_downloaded_only_by_the_id_the_caller_gives(self):
        steps = [s for s in self.steps() if "download-artifact@" in s.get("uses", "")]
        self.assertEqual([s["with"]["artifact-ids"] for s in steps],
                         ["${{ inputs.surfaces-artifact-id }}", "${{ inputs.evidence-artifact-id }}"])
        for step, name in zip(steps, ("surfaces", "evidence")):
            self.assertEqual(step["if"], f"inputs.{name}-artifact-id != ''")
            self.assertNotIn("name", step["with"])
            self.assertNotIn("pattern", step["with"])

    def test_the_downloaded_scan_report_is_passed_to_lydite(self):
        report = self.temp / "scan-report" / "scan.json"
        report.parent.mkdir()
        report.write_text("{}")
        self.assertEqual(self.render(self.DOCUMENT).returncode, 0)
        self.assertIn(f"--reports {report.parent}", self.calls.read_text())

    def test_the_downloaded_surfaces_are_passed_to_lydite(self):
        surfaces = self.temp / "referral-surfaces" / "referral-surfaces.json"
        surfaces.parent.mkdir()
        surfaces.write_text("{}")
        self.assertEqual(self.render(self.DOCUMENT).returncode, 0)
        self.assertIn(f"--surfaces {surfaces}", self.calls.read_text())

    def test_a_report_directory_the_checkout_links_elsewhere_is_not_written_through(self):
        target = self.temp / "elsewhere"
        target.mkdir()
        (target / "review.json").write_text("theirs")
        (self.work / ".lydite-reports").symlink_to(target)
        report = "mkdir -p .lydite-reports; echo ours > .lydite-reports/review.json; "
        self.assertEqual(self.render(f"{report} {self.DOCUMENT}").returncode, 0)
        self.assertEqual((target / "review.json").read_text(), "theirs")


class Publish(Case):
    def test_no_step_reaches_the_pull_request_when_posting_is_off(self):
        for step in action_steps("publish/action.yml"):
            if step.get("id") not in ("render", "deferred"):
                self.assertIn("inputs.post == 'true'", step["if"])

    def comment(self, *users, token="ghs_installation", me=None, fails=False):
        """Runs the fallback comment step over a pull request whose comments open with the marker.

        Without `me`, `gh api user` fails.
        """
        marker = "<!-- lydite:results -->"
        page = self.tmp / "comments.json"
        page.write_text(json.dumps([
            {"id": number, "body": f"{marker}\nverdict", "user": user}
            for number, user in enumerate(users, 1)
        ]))
        # `gh api` prints a failed request's error body on stdout.
        whoami = f'echo "{me}"; exit' if me else """echo '{"message":"Server Error"}'; exit 1"""
        self.stub("gh", f'[ "$2" = user ] && {{ {whoami}; }}\n'
                  'while [ $# -gt 0 ]; do [ "$1" = --jq ] && '
                  f'exec jq -r "$2" "{page}"; shift; done')
        body = self.temp / "lydite-comment.md"
        body.write_text(f"{marker}\nverdict\n")
        step = next(s for s in action_steps("publish/action.yml") if "-X PATCH" in s.get("run", ""))
        done = self.run_step(step, BODY_FILE=str(body), NUMBER="7", REPO="acme/app",
                             GH_TOKEN=token)
        self.assertEqual(done.returncode != 0, fails, done.stderr)
        return self.calls.read_text()

    def test_the_standing_comment_edited_is_the_bots_not_a_users(self):
        calls = self.comment({"type": "User"}, {"type": "Bot"})
        self.assertIn("-X PATCH repos/acme/app/issues/comments/2 ", calls)

    def test_an_installation_token_looks_up_no_user_and_leaves_a_users_comment_alone(self):
        calls = self.comment({"type": "User", "login": "stranger"})
        self.assertNotIn("gh api user", calls)
        self.assertNotIn("-X PATCH", calls)
        self.assertIn("-X POST repos/acme/app/issues/7/comments", calls)

    def test_the_standing_comment_of_a_personal_token_is_its_own_users(self):
        calls = self.comment({"type": "User", "login": "stranger"},
                             {"type": "User", "login": "owner"},
                             token="github_pat_owner", me="owner")
        self.assertIn("-X PATCH repos/acme/app/issues/comments/2 ", calls)

    def test_a_personal_token_whose_user_cannot_be_read_posts_nothing(self):
        calls = self.comment({"type": "User", "login": "owner"},
                             token="github_pat_owner", fails=True)
        self.assertIn("gh api user", calls)
        self.assertNotIn("-X ", calls)


class ForkRun(Case):
    """`lydite.yml` on a fork's pull request, whose token cannot write."""

    FORK = "github.event.pull_request.head.repo.full_name != github.repository"

    def test_nothing_is_posted(self):
        path = ".github/workflows/lydite.yml"
        review = next(s for s in job(path, "referral")["steps"] if "review@" in s.get("uses", ""))
        publish = next(s for s in job(path, "publish")["steps"] if "publish@" in s.get("uses", ""))
        self.assertIn(self.FORK, review["with"]["status-out"])
        self.assertIn("head.repo.full_name == github.repository", publish["with"]["post"])
        split = job(".github/workflows/lydite-referral-publish.yml", "referral-publish")
        self.assertIn("head.repo.full_name == github.repository", split["if"])


class PostedStatus(Case):
    """The statuses the same-repository workflows post with their own token."""

    def test_the_documents_target_url_is_posted(self):
        url = "https://example.com/runs/1"
        status = self.temp / "status.json"
        status.write_text(json.dumps({"sha": HEAD, "state": "success", "context": "lydite/referral",
                                      "description": "the verdict", "target_url": url}))
        self.stub("gh", "")
        for name, count in (("referral-publish", 1), ("clearance", 2)):
            jobs = load(f".github/workflows/lydite-{name}.yml")["jobs"].values()
            steps = [s for j in jobs for s in j["steps"]
                     if re.search(r"gh api -X POST \S*/statuses/", s.get("run", ""))]
            self.assertEqual(len(steps), count, name)
            for number, step in enumerate(steps):
                with self.subTest(workflow=name, step=number):
                    self.calls.write_text("")
                    done = self.run_step(step, STATUS_FILE=str(status), REPO="acme/app")
                    self.assertEqual(done.returncode, 0, done.stderr)
                    self.assertIn(f"-f target_url={url} ", self.calls.read_text())




class ForkHold(Case):
    """The job that holds a fork's commit until it is measured or a maintainer clears it."""

    def setUp(self):
        super().setUp()
        self.job = job(FORK_WORKFLOW, "hold")

    def runs(self, action, base, head="someone/app", changes=None, event="pull_request_target"):
        """Evaluates the job's `if:`, whose operators are the only part of it Python spells otherwise."""
        values = {
            "github.event.pull_request.head.repo.full_name": head,
            "github.event.pull_request.base.ref": base,
            "github.event.repository.default_branch": "main",
            "github.event.changes.base": changes,
            "github.event.action": action,
            "github.event_name": event,
            "github.repository": "acme/app",
        }
        condition = " ".join(self.job["if"].split()).replace("&&", "and").replace("||", "or")
        for name, value in values.items():
            condition = condition.replace(name, repr(value))
        return bool(eval(condition))

    def test_it_runs_for_every_event_that_brings_a_forks_commit_to_a_base(self):
        retarget = {"ref": {"from": "other"}}
        for base in ("main", "release"):
            with self.subTest(base=base):
                for action in ("opened", "reopened", "synchronize", "closed"):
                    self.assertTrue(self.runs(action, base), action)
                    self.assertFalse(self.runs(action, base, head="acme/app"), action)
                self.assertTrue(self.runs("edited", base, changes=retarget))
                self.assertFalse(self.runs("edited", base))
                self.assertFalse(self.runs("completed", base, event="workflow_run"))

    def test_it_can_write_a_status_and_nothing_else(self):
        self.assertEqual(self.job["permissions"], {"statuses": "write", "pull-requests": "read"})

    def test_it_takes_nothing_from_the_change(self):
        self.assertEqual(len(self.job["steps"]), 1)
        self.assertNotIn("uses", self.job["steps"][0])

    HELD = {
        "main": "waiting for lydite to measure this commit - if no run starts, comment /lydite clear",
        "release": "not measured into this branch - comment /lydite clear",
    }

    RUN = "https://github.com/acme/app/actions/runs/1"
    GATE = "the isolation gate failed against the default branch - split the change"

    @staticmethod
    def status(state, measured=None, context="lydite/referral"):
        """A status, marked as `fork-publish` marks the verdict it measured against the default branch."""
        url = ForkHold.RUN + (f"#lydite-default={measured}" if measured else "")
        return {"state": state, "description": "", "context": context, "target_url": url}

    def hold(self, base, *pages, others=(), fails=None, action="opened", then=None):
        """Runs the step with the commit's statuses as GitHub pages them, newest first, and returns what it posted.

        `then` is what the statuses read as once it has posted, by default the same.
        """
        self.calls.write_text("")
        self.stub("sleep", "")
        later = self.tmp / "later.json"
        later.write_text(json.dumps(then or []))
        posted = f"grep -q -- '-X POST' {self.calls}" if then else "false"
        statuses = self.tmp / "statuses.json"
        statuses.write_text("".join(json.dumps(page) for page in pages or ([],)))
        pulls = self.tmp / "pulls.json"
        own = [(HEAD, base, True)] if action != "closed" else []
        pulls.write_text(json.dumps([
            {"headRefOid": sha, "baseRefName": into, "isCrossRepository": fork}
            for sha, into, fork in (*own, ("c" * 40, "main", False), ("c" * 40, base, False),
                                    *((HEAD, *other) for other in others))
        ]))
        self.stub("gh", f'case "$*" in *"-X POST"*) ;; "pr list "*) cat "{pulls}"; exit {int(fails == "pulls")} ;; '
                        f'*) if {posted}; then cat "{later}"; else cat "{statuses}"; fi; exit {int(fails == "statuses")} ;; esac')
        done = self.run_step(self.job["steps"][0], REPO="acme/app", HEAD_SHA=HEAD, BASE_BRANCH=base,
                             DEFAULT_BRANCH="main", ACTION=action)
        self.assertEqual(done.returncode == 0, fails is None, done.stderr)
        return [line for line in self.calls.read_text().splitlines() if "-X POST" in line]

    def assert_post(self, posts, state, description, url=""):
        self.assertLessEqual(len(description), 140)
        self.assertEqual(posts, [f"gh api -X POST repos/acme/app/statuses/{HEAD} -f state={state} "
                                 f"-f context=lydite/referral -f description={description} -f target_url={url} --silent"])

    def assert_held(self, posts, base):
        self.assert_post(posts, "pending", self.HELD[base])

    def assert_failing(self, posts):
        self.assert_post(posts, "failure", self.GATE, self.RUN + "#lydite-default=failure")

    def test_a_commit_is_held_as_pending(self):
        for base in self.HELD:
            for pages in ([], [self.status("success")], [self.status("success", "success")], [self.status("error")]):
                with self.subTest(base=base, pages=pages):
                    self.assert_held(self.hold(base, pages), base)

    FAILED = {"state": "failure", "description": "", "context": "lydite/referral",
              "target_url": RUN + "#lydite-default=failure"}

    def test_a_gate_that_failed_against_the_default_branch_is_put_back_while_the_commit_is_open_into_it(self):
        cleared = [self.status("success"), self.status("success", context="lydite/clearance"), self.status("pending")]
        for pages in ([[*cleared, self.FAILED]], [cleared, [self.FAILED]]):
            with self.subTest(pages=pages):
                self.assert_failing(self.hold("main", *pages, then=[self.FAILED]))
                self.assert_failing(self.hold("release", *pages, others=[("main", True)], then=[self.FAILED]))
        self.assert_held(self.hold("release", [self.FAILED]), "release")

    def test_a_failure_a_newer_measurement_replaced_is_not_put_back(self):
        for state in ("success", "pending"):
            with self.subTest(state=state):
                self.assert_held(self.hold("main", [self.status("success"), self.status(state, state), self.FAILED]),
                                 "main")

    def test_a_failure_another_run_posted_is_not_the_default_branchs(self):
        self.assert_held(self.hold("main", [self.status("success"), self.status("failure")]), "main")
        self.assert_held(self.hold("main", [self.status("failure")]), "main")
        self.assert_held(self.hold("main", [self.status("failure", context="ci")]), "main")

    def test_a_status_that_would_change_nothing_is_not_posted(self):
        for base in self.HELD:
            self.assertEqual(self.hold(base, [self.status("pending")]), [])
        self.assertEqual(self.hold("main", [self.FAILED]), [])

    def test_a_fork_never_puts_an_unclearable_failure_on_a_commit_open_from_this_repository(self):
        for pages in ([self.FAILED], [self.status("success"), self.FAILED]):
            for others in ([("release", False)], [("dev", True), ("release", False)]):
                with self.subTest(pages=pages, others=others):
                    self.assert_post(self.hold("main", pages, others=others), "pending",
                                     self.GATE + " or comment /lydite clear", self.RUN + "#lydite-default=failure")

    def test_a_failure_this_repositorys_own_run_posted_stands(self):
        for base, other in (("main", "release"), ("release", "main")):
            self.assertEqual(self.hold(base, [self.status("failure"), self.FAILED], others=[(other, False)]), [])

    def test_closing_the_pull_request_into_the_default_branch_releases_the_ones_left(self):
        def closed(status, *others):
            return self.hold("main", [status], others=others, action="closed")
        self.assert_post(closed(self.FAILED, ("release", True)), "pending", self.HELD["release"])
        self.assertEqual(closed(self.FAILED, ("release", True), ("main", True)), [])
        self.assertEqual(closed(self.FAILED), [])
        for state in ("success", "pending"):
            self.assertEqual(closed(self.status(state), ("release", True)), [])

    def test_a_commit_open_from_this_repository_is_left_to_its_own_run_only_for_the_same_branch(self):
        for base, other in (("main", "release"), ("release", "main")):
            with self.subTest(base=base):
                self.assertEqual(self.hold(base, [self.status("success")], others=[(base, False)]), [])
                self.assert_held(self.hold(base, [self.status("success")], others=[(other, False)]), base)

    def test_a_commit_with_no_status_is_held_whoever_else_opened_it(self):
        self.assert_held(self.hold("main", [self.status("success", context="ci")], others=[("main", False)]), "main")

    def test_it_reads_every_open_pull_request_and_every_status(self):
        self.hold("main")
        calls = self.calls.read_text()
        self.assertIn("gh pr list --repo acme/app --state open --limit 100000 "
                      "--json headRefOid,baseRefName,isCrossRepository\n", calls)
        self.assertIn(f"gh api --paginate repos/acme/app/commits/{HEAD}/statuses?per_page=100\n", calls)

    def test_a_commit_is_held_when_github_cannot_be_read(self):
        for read in ("statuses", "pulls"):
            with self.subTest(read=read):
                self.assert_post(self.hold("main", [self.status("success")], fails=read), "pending",
                                 "the open pull requests could not be read - comment /lydite clear")
                self.assertEqual(self.hold("main", [self.status("success")], fails=read, action="closed"), [])
        self.assertEqual(self.hold("main", [self.FAILED], fails="pulls"), [])

    def test_no_workflow_a_fork_writes_can_keep_it_waiting(self):
        self.assertNotIn("concurrency", load(FORK_WORKFLOW))
        self.assertNotIn("concurrency", self.job)

    def test_a_failure_posted_while_it_ran_is_put_back(self):
        passed, late = [self.status("success")], [self.status("pending"), self.FAILED]
        posts = self.hold("main", passed, then=late)
        self.assertEqual(len(posts), 2)
        self.assert_held(posts[:1], "main")
        self.assert_failing(posts[1:])

    def test_a_pass_posted_while_it_ran_stands(self):
        self.assert_held(self.hold("main", then=[self.status("success", "success")]), "main")


class ForkPublish(Case):
    RELEASE = {"sha": "d" * 40, "ref": "release"}

    def setUp(self):
        super().setUp()
        self.steps = job(FORK_WORKFLOW, "fork-publish")["steps"]

    def pull(self, **overrides):
        pull = {
            "number": 7,
            "title": "feat: a change",
            "state": "open",
            "head": {"sha": HEAD, "repo": {"full_name": "someone/app"}},
            "base": {"sha": "b" * 40, "ref": "main"},
        }
        return {**pull, **overrides}

    def answer(self, document, listed=(), statuses=(), later=None):
        """Answers `gh pr list` with one listing, the statuses with another and every other read with one document."""
        after = self.tmp / "after.json"
        after.write_text(later or json.dumps(listed))
        history = self.tmp / "history.json"
        history.write_text(json.dumps(statuses))
        path = self.tmp / "answer.json"
        path.write_text(json.dumps(document))
        listing = self.tmp / "listing.json"
        listing.write_text(json.dumps(listed))
        self.stub("gh", f'case "$*" in *"-X POST"*) ;; "pr list "*) if grep -q -- "-X POST" {self.calls}; then cat "{after}"; else cat "{listing}"; fi ;; *"/statuses?"*) cat "{history}" ;; *) cat "{path}" ;; esac')

    def resolve(self, pulls):
        self.answer(pulls)
        return self.run_step(
            by_id(self.steps, "pr"),
            REPO="acme/app",
            DEFAULT_BRANCH="main",
            HEAD_REPO="someone/app",
            HEAD_OWNER="someone",
            HEAD_BRANCH="topic",
            HEAD_SHA=HEAD,
            EVENT=str(self.temp / "event.json"),
        )

    def test_the_pull_request_is_the_one_whose_head_the_run_measured(self):
        self.assertEqual(self.resolve([self.pull()]).returncode, 0)
        self.assertEqual(self.outputs()["number"], "7")
        event = json.loads((self.temp / "event.json").read_text())
        self.assertEqual(event["number"], 7)
        self.assertEqual(event["pull_request"]["head"]["sha"], HEAD)
        self.assertIn("state=open", self.calls.read_text())
        self.assertIn("base=main", self.calls.read_text())

    def test_no_pull_request_is_guessed(self):
        moved = self.pull(head={"sha": "c" * 40, "repo": {"full_name": "someone/app"}})
        other = self.pull(head={"sha": HEAD, "repo": {"full_name": "someone/other"}})
        gone = self.pull(head={"sha": HEAD, "repo": None})
        for pulls in ([], [moved], [other], [gone]):
            with self.subTest(pulls=pulls):
                self.assertEqual(self.resolve(pulls).returncode, 0)
                self.assertNotIn("number", self.outputs())

    def git(self, *args):
        """Runs git without the machine's own configuration, which can ask for signatures."""
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                              cwd=self.work, check=True, capture_output=True, text=True,
                              env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull,
                                   "GIT_CONFIG_SYSTEM": os.devnull}).stdout.strip()

    def commit(self, files):
        """Commits exactly these files, a path to its content."""
        self.git("rm", "-rfq", "--ignore-unmatch", ".")
        for name, content in files.items():
            path = self.work / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "a commit")

    def base(self, branched, main, directory=".", unrelated=False):
        """Runs the base step on a fork that branched at one tree while main moved on to another."""
        self.output.write_text("")
        repo = tempfile.TemporaryDirectory(dir=self.tmp)
        self.addCleanup(repo.cleanup)
        self.work = pathlib.Path(repo.name)
        self.git("init", "-q", "-b", "main")
        self.commit(branched)
        self.git("tag", "branched")
        self.commit(main)
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        if unrelated:
            self.git("checkout", "-q", "--orphan", "topic")
        else:
            self.git("checkout", "-q", "-b", "topic", "branched")
        self.commit({**branched, "fork.txt": "the fork's"})
        return self.run_step(by_id(self.steps, "base"), DEFAULT_BRANCH="main", DIR=directory)

    def test_exemptions_that_changed_on_the_default_branch_since_the_merge_base_are_reported(self):
        root, nested = ".lydite/exemptions.yml", "app/.lydite/exemptions.yml"
        for name, branched, main, directory, changed in (
            ("unchanged", {root: "a"}, {root: "a", "other.txt": "b"}, ".", "false"),
            ("absent", {}, {"other.txt": "b"}, ".", "false"),
            ("changed", {root: "a"}, {root: "b"}, ".", "true"),
            ("added", {}, {root: "a"}, ".", "true"),
            ("removed", {root: "a"}, {}, ".", "true"),
            ("changed in the scan root", {nested: "a"}, {nested: "b"}, "app", "true"),
            ("changed outside the scan root", {root: "a", nested: "a"}, {root: "b", nested: "a"}, "app", "false"),
        ):
            with self.subTest(name):
                done = self.base(branched, main, directory)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(self.outputs(), {"sha": self.git("rev-parse", "branched"),
                                                  "exemptions-changed": changed})

    def test_a_merge_base_or_a_comparison_that_fails_yields_no_base(self):
        for name, options in (("unrelated histories", {"unrelated": True}),
                              ("a scan root outside the repository", {"directory": "../elsewhere"})):
            with self.subTest(name):
                self.assertNotEqual(self.base({"a.txt": "a"}, {"a.txt": "b"}, **options).returncode, 0)
                self.assertEqual(self.outputs(), {})

    HERE = {"headRefOid": HEAD, "baseRefName": "main", "isCrossRepository": True}
    ELSEWHERE = {"headRefOid": HEAD, "baseRefName": "release", "isCrossRepository": True}

    RUN = "https://github.com/acme/app/actions/runs/2"

    def post(self, pull, state="pending", changed="false", listed=(HERE,), statuses=(), later=None):
        """Runs the status step with the open pull requests as GitHub has them just before posting."""
        self.calls.write_text("")
        self.output.write_text("")
        self.answer(pull, listed, statuses, later)
        status = self.temp / "status.json"
        status.write_text(json.dumps({"sha": HEAD, "state": state, "context": "lydite/referral",
                                      "description": "the verdict"}))
        done = self.run_step(by_id(self.steps, "status"), REPO="acme/app", NUMBER="7", HEAD_SHA=HEAD,
                             DEFAULT_BRANCH="main", STATUS_FILE=str(status), EXEMPTIONS_CHANGED=changed,
                             RUN_URL=self.RUN)
        self.assertEqual(done.returncode, 0, done.stderr)
        for line in self.calls.read_text().splitlines():
            if "-X POST" in line:
                self.assertIn(f"-f target_url={self.RUN}#lydite-default={state} ", line)
        self.assertIn("gh api repos/acme/app/pulls/7\n", self.calls.read_text())
        return [line for line in self.calls.read_text().splitlines() if "-X POST" in line]

    def assert_posted(self, posts, state, description):
        self.assertEqual(len(posts), 1, posts)
        self.assertIn(f"-X POST repos/acme/app/statuses/{HEAD} -f state={state} "
                      f"-f context=lydite/referral -f description={description}", posts[0])

    def test_the_verdict_is_posted_to_the_head(self):
        for state in ("success", "pending", "failure"):
            with self.subTest(state=state):
                self.assert_posted(self.post(self.pull(), state=state), state, "the verdict")
                self.assertEqual(self.outputs(), {"posted": "true", "held": ""})

    def test_a_pass_from_exemptions_that_changed_since_is_held(self):
        for state, posted, description in (
            ("success", "pending", "exemptions changed since this branched"),
            ("pending", "pending", "the verdict"),
            ("failure", "failure", "the verdict"),
        ):
            with self.subTest(state=state):
                self.assert_posted(self.post(self.pull(), state=state, changed="true"), posted, description)
                self.assertEqual(self.outputs()["posted"], "true")
                self.assertEqual(self.outputs()["held"].startswith(description), state == "success")

    def test_a_pass_on_a_commit_also_open_into_another_base_is_held(self):
        for state, posted, description in (
            ("success", "pending", "also open into another branch"),
            ("pending", "pending", "the verdict"),
            ("failure", "failure", "the verdict"),
        ):
            for changed in ("false", "true"):
                with self.subTest(state=state, changed=changed):
                    posts = self.post(self.pull(), state=state, changed=changed, listed=(self.ELSEWHERE, self.HERE))
                    self.assert_posted(posts, posted, description)
                    self.assertEqual(self.outputs()["held"].startswith(description), state == "success")

    def test_another_commit_open_into_another_base_holds_nothing(self):
        other = {"headRefOid": "c" * 40, "baseRefName": "release", "isCrossRepository": False}
        self.assert_posted(self.post(self.pull(), state="success", listed=(other, self.HERE)), "success", "the verdict")

    def test_every_open_pull_request_is_listed_whatever_branch_or_fork_it_is_from(self):
        self.post(self.pull())
        self.assertIn("gh pr list --repo acme/app --state open --limit 100000 --json headRefOid,baseRefName,isCrossRepository\n",
                      self.calls.read_text())

    def test_a_commit_open_from_this_repository_into_the_same_branch_is_left_to_its_own_run(self):
        ours = {**self.HERE, "isCrossRepository": False}
        self.assertEqual(self.post(self.pull(), state="success", listed=(self.HERE, ours)), [])
        self.assertEqual(self.outputs(), {})

    def test_a_commit_open_from_this_repository_into_another_branch_does_not_hide_the_verdict(self):
        ours = {**self.ELSEWHERE, "isCrossRepository": False}
        for state, posted, description in (("success", "pending", "also open into another branch"),
                                           ("failure", "pending", "the isolation gate failed")):
            with self.subTest(state=state):
                self.assert_posted(self.post(self.pull(), state=state, listed=(self.HERE, ours)), posted, description)

    def test_a_pass_is_held_once_the_commit_nears_githubs_limit_of_statuses(self):
        def history(count):
            return [{"state": "pending", "description": "", "context": "lydite/referral"}] * count
        self.assert_posted(self.post(self.pull(), state="success", statuses=history(899)), "success", "the verdict")
        self.assert_posted(self.post(self.pull(), state="success", statuses=history(900)), "pending", "too many statuses")

    def test_a_verdict_that_already_stands_is_not_posted_again(self):
        standing = {"state": "pending", "description": "the verdict", "context": "lydite/referral",
                    "target_url": "https://github.com/acme/app/actions/runs/1#lydite-default=pending"}
        self.assertEqual(self.post(self.pull(), statuses=[standing]), [])
        self.assertEqual(self.outputs()["posted"], "true")
        for change in ({"state": "success"}, {"description": "other"}, {"target_url": None}):
            with self.subTest(change=change):
                self.assert_posted(self.post(self.pull(), statuses=[{**standing, **change}]), "pending", "the verdict")

    def test_a_failure_this_repositorys_own_run_posted_stands(self):
        ours = {**self.ELSEWHERE, "isCrossRepository": False}
        own = {"state": "failure", "description": "", "context": "lydite/referral", "target_url": self.RUN}
        for state in ("success", "pending", "failure"):
            with self.subTest(state=state):
                self.assertEqual(self.post(self.pull(), state=state, listed=(self.HERE, ours), statuses=[own]), [])
                self.assertEqual(self.outputs(), {})

    def test_a_pass_is_withdrawn_when_the_commit_was_opened_into_another_branch_meanwhile(self):
        for later in (json.dumps([self.HERE, self.ELSEWHERE]), None):
            with self.subTest(later=later):
                posts = self.post(self.pull(), state="success", later=later or "not json")
                self.assertEqual(len(posts), 2)
                self.assertIn("-f state=success ", posts[0])
                self.assert_posted(posts[1:], "pending", "also open into another branch")
                self.assertTrue(self.outputs()["held"].startswith("also open into another branch"))

    def test_no_verdict_is_posted_once_the_pull_request_has_moved(self):
        moved = {"sha": "c" * 40, "repo": {"full_name": "someone/app"}}
        for change in ({"state": "closed"}, {"head": moved}, {"base": self.RELEASE}):
            with self.subTest(change=change):
                self.assertEqual(self.post(self.pull(**change), state="success"), [])
                self.assertEqual(self.outputs(), {})

    def test_nothing_runs_without_a_pull_request_into_the_default_branch(self):
        for step in self.steps:
            if step.get("id") != "pr":
                self.assertIn(step["if"], ("steps.pr.outputs.number != ''",
                                           "steps.status.outputs.posted == 'true'"))

    def gather(self, review, held=""):
        reports = self.work / ".lydite-reports"
        reports.mkdir()
        (reports / "review.json").write_text(json.dumps(review))
        (reports / "committed.json").write_text('{"command": "review", "verdict": "pass"}')
        out = self.temp / "reports"
        done = self.run_step(by_id(self.steps, "gather"), DIR=".", REPORTS=str(out), HELD=held,
                             RUN_URL="https://github.com/acme/app/actions/runs/1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual([str(path.relative_to(out)) for path in out.rglob("*") if path.is_file()],
                         ["lydite-reports-referral/review.json"])
        return json.loads((out / "lydite-reports-referral/review.json").read_text())

    def test_the_comment_shows_the_referral_and_agrees_with_the_status(self):
        other = {"status": "context", "label": "dependencies", "value": "none"}
        link = {"status": "context", "label": "scan, test and mutation",
                "value": "not shown for a fork, see its own run: https://github.com/acme/app/actions/runs/1"}
        passed = {"command": "review", "verdict": "pass",
                  "rows": [other, {"status": "pass", "label": "referral", "value": "exempt: docs"}]}
        held = {"command": "review", "verdict": "refer",
                "rows": [other, {"status": "refer", "label": "referral", "value": "the reason"}, link]}
        self.assertEqual(self.gather(passed), {**passed, "rows": [*passed["rows"], link]})
        self.setUp()
        self.assertEqual(self.gather(passed, held="the reason"), held)

    def test_a_held_verdict_with_no_referral_row_fails_the_step(self):
        (self.work / ".lydite-reports").mkdir()
        (self.work / ".lydite-reports/review.json").write_text(json.dumps({"verdict": "pass", "rows": []}))
        done = self.run_step(by_id(self.steps, "gather"), DIR=".", REPORTS=str(self.temp / "reports"),
                             HELD="the reason", RUN_URL=self.RUN)
        self.assertNotEqual(done.returncode, 0)

    def test_no_artifact_of_the_fork_is_downloaded(self):
        self.assertNotIn("actions", job(FORK_WORKFLOW, "fork-publish")["permissions"])
        for step in self.steps:
            self.assertNotIn("run download", step.get("run", ""))
            self.assertNotIn("download-artifact", step.get("uses", ""))

    def test_the_fork_tree_is_never_given_a_credential(self):
        checkout = next(s for s in self.steps if "actions/checkout@" in s.get("uses", ""))
        self.assertIs(checkout["with"]["persist-credentials"], False)

    def test_it_runs_only_once_a_forks_run_has_completed(self):
        self.assertTrue(job(FORK_WORKFLOW, "fork-publish")["if"].startswith("github.event_name == 'workflow_run' &&"))

    def test_no_evidence_from_the_fork_reaches_the_referral(self):
        review = next(s for s in self.steps if "review@" in s.get("uses", ""))
        self.assertNotIn("reports", review["with"])


if __name__ == "__main__":
    unittest.main()
