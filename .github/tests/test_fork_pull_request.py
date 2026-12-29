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
CLEARANCE = ".github/workflows/lydite-clearance.yml"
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
                "GITHUB_EVENT_PATH": str(self.tmp / "event.json"),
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

    def test_the_event_is_passed_only_when_given(self):
        for event in ("", "/tmp/event.json"):
            with self.subTest(event=event):
                self.calls.write_text("")
                self.assertEqual(self.review(f"{self.REPORT} exit 0", EVENT=event).returncode, 0)
                self.assertEqual("--event /tmp/event.json" in self.calls.read_text(), bool(event))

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

    def test_a_status_is_rendered_where_the_caller_asks(self):
        self.review(self.REPORT, STATUS_OUT="/s.json")
        self.assertIn("--publish --status-out /s.json", self.calls.read_text())


class ReferralPublish(Case):
    DOCUMENT = 'echo "{}" > "${RUNNER_TEMP}/lydite-status.json"; '
    git = '[ "$*" = "merge-base HEAD origin/release" ] && echo abc123'

    def steps(self):
        return job(".github/workflows/lydite-referral-publish.yml", "referral-publish")["steps"]

    def render(self, body):
        self.stub("lydite", body)
        self.stub("git", self.git)
        step = next(s for s in self.steps() if s.get("name") == "render the referral verdict")
        self.assertEqual(step["env"]["BASE_BRANCH"], "${{ github.base_ref }}")
        return self.run_step(step, DIR=".", BASE_BRANCH="release")

    def test_the_change_is_measured_against_the_branch_it_merges_into(self):
        self.assertEqual(self.render(self.DOCUMENT).returncode, 0)
        self.assertIn("--base abc123", self.calls.read_text())

    def test_a_base_that_cannot_be_resolved_fails_the_job_before_a_verdict(self):
        self.git = "exit 1"
        self.assertNotEqual(self.render(self.DOCUMENT).returncode, 0)
        self.assertNotIn("lydite review", self.calls.read_text())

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


def runs(path, name, event, head):
    """Whether the job's `if` holds for an event, whose pull request has its head in `head`."""
    context = {
        "github.event_name": event,
        "github.repository": "o/r",
        "github.event.pull_request.head.repo.full_name": head,
    }
    condition = job(path, name)["if"].removeprefix("${{").removesuffix("}}").strip()
    condition = re.sub(r"github\.[\w.]+", lambda m: repr(context[m[0]]), condition)
    condition = re.sub(r"!(?!=)", " not ", condition.replace("cancelled()", "False"))
    return bool(eval(condition.replace("&&", " and ").replace("||", " or ")))


class Referral(Case):
    LYDITE = ".github/workflows/lydite.yml"
    PUBLISH = ".github/workflows/lydite-referral-publish.yml"

    def test_only_a_pull_request_run_decides_a_referral(self):
        others = ("pull_request_target", "pull_request_review", "push", "workflow_dispatch", "merge_group")
        for path, name in ((self.LYDITE, "evidence"), (self.LYDITE, "referral"), (self.PUBLISH, "referral-publish")):
            with self.subTest(name):
                self.assertTrue(runs(path, name, "pull_request", "o/r"))
                for event in others:
                    self.assertFalse(runs(path, name, event, "o/r"), event)

    def test_a_fork_is_decided_only_where_the_verdict_can_be_rendered_unposted(self):
        self.assertTrue(runs(self.LYDITE, "referral", "pull_request", "fork/r"))
        self.assertFalse(runs(self.PUBLISH, "referral-publish", "pull_request", "fork/r"))

    def test_a_referral_does_not_wait_for_its_evidence_to_succeed(self):
        self.assertIn("!cancelled()", job(self.LYDITE, "referral")["if"])

    def test_a_run_for_another_event_does_not_cancel_the_one_that_decides(self):
        self.assertIn("${{ github.event_name }}", load(self.LYDITE)["concurrency"]["group"])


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
                     if re.search(r"gh api -X POST \S*/statuses/", s.get("run", "")) and s.get("id") != "verdict"]
            self.assertEqual(len(steps), count, name)
            for number, step in enumerate(steps):
                with self.subTest(workflow=name, step=number):
                    self.calls.write_text("")
                    done = self.run_step(step, STATUS_FILE=str(status), REPO="acme/app")
                    self.assertEqual(done.returncode, 0, done.stderr)
                    self.assertIn(f"-f target_url={url} ", self.calls.read_text())




class ForkClearance(Case):
    """`lydite-clearance.yml` on a fork's pull request, whose commit has no verdict yet."""

    def setUp(self):
        super().setUp()
        self.steps = job(CLEARANCE, "clearance")["steps"]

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

    def fork(self, permission="write", unrelated=False, open_from="mallory/app"):
        """Runs the fork step on a fork that branched before main moved on."""
        self.output.write_text("")
        repo = tempfile.TemporaryDirectory(dir=self.tmp)
        self.addCleanup(repo.cleanup)
        self.work = pathlib.Path(repo.name)
        self.git("init", "-q", "-b", "main")
        self.commit({"a.txt": "a"})
        self.git("tag", "branched")
        self.commit({"a.txt": "b"})
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        if unrelated:
            self.git("checkout", "-q", "--orphan", "topic")
        else:
            self.git("checkout", "-q", "-b", "topic", "branched")
        self.commit({"a.txt": "a", "fork.txt": "the fork's"})
        (self.temp / "lydite-fork-event.json").unlink(missing_ok=True)
        (self.tmp / "pull.json").write_text(json.dumps({"number": 7, "title": "feat!: $(id)", "head": {"sha": "f" * 40}}))
        answer = f"echo {permission}" if isinstance(permission, str) else (
            f'echo "gh: the answer (HTTP {permission})" >&2; exit 1')
        (self.tmp / "open.json").write_text(json.dumps([{"head": {"sha": self.git("rev-parse", "HEAD"), "repo": repo},
                                                         "base": {"repo": {"full_name": "acme/app"}}}
                                                        for repo in (None, {"full_name": open_from})]))
        self.stub("gh", f'case "$*" in */pulls/7*) cat "{self.tmp}/pull.json" ;; '
                        f'*--paginate*state=open*) jq -r "${{@: -1}}" "{self.tmp}/open.json" ;; *) {answer} ;; esac')
        return self.run_step(by_id(self.steps, "fork"), REPO="acme/app", NUMBER="7", LOGIN="alice", BASE_BRANCH="main")

    def test_the_base_is_the_merge_base_with_the_pull_requests_branch(self):
        for permission in ("admin", "maintain", "write"):
            with self.subTest(permission=permission):
                self.assertEqual(self.fork(permission).returncode, 0)
                self.assertEqual(self.outputs(), {"base": self.git("rev-parse", "branched")})
                # The commit decided is the one that was read, wherever the head is by now.
                self.assertEqual(json.loads((self.temp / "lydite-fork-event.json").read_text()), {
                    "number": 7, "pull_request": {"number": 7, "title": "feat!: $(id)",
                                                  "head": {"sha": self.git("rev-parse", "HEAD")}}})
        self.assertIn("gh api repos/acme/app/collaborators/alice/permission ", self.calls.read_text())

    def test_a_comment_without_write_access_decides_nothing(self):
        for permission in ("read", "none", 404):
            with self.subTest(permission=permission):
                self.assertEqual(self.fork(permission).returncode, 0)
                self.assertEqual(self.outputs(), {})

    def test_a_commit_open_from_this_repository_is_left_to_its_own_run(self):
        self.assertEqual(self.fork(open_from="acme/app").returncode, 0)
        self.assertEqual(self.outputs(), {})

    def test_a_permission_that_cannot_be_read_stops_the_job(self):
        self.assertNotEqual(self.fork(502).returncode, 0)
        self.assertEqual(self.outputs(), {})

    def test_histories_with_no_merge_base_fail_the_step(self):
        self.assertNotEqual(self.fork(unrelated=True).returncode, 0)
        self.assertEqual(self.outputs(), {})

    URL = "https://github.com/acme/app/actions/runs/2"

    def post(self, state, standing="", comment="/lydite explain"):
        """Runs the verdict step on a commit whose referral is `standing`, and returns the states it posted."""
        self.calls.write_text("")
        status = self.temp / "status.json"
        status.write_text(json.dumps({"sha": HEAD, "state": state, "context": "lydite/referral",
                                      "description": "the verdict", "target_url": self.URL}))
        (self.tmp / "event.json").write_text(json.dumps({"comment": {"body": comment}}))
        # The referral is on the second page, which `gh` reads only when told to.
        (self.tmp / "first.json").write_text(json.dumps({"statuses": [{"context": "ci", "state": "failure"}]}))
        (self.tmp / "second.json").write_text(json.dumps({"statuses": [
            {"context": "lydite/referral", "state": standing}] if standing else []}))
        self.stub("gh", f'cd "{self.tmp}"; [ "$2" != -X ] || exit 0; pages=first.json; '
                        f'case "$*" in *--paginate*) pages="first.json second.json" ;; esac; jq -r "${{@: -1}}" $pages')
        done = self.run_step(by_id(self.steps, "verdict"), REPO="acme/app", STATUS_FILE=str(status))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.outputs()["state"], state)
        self.posted = [line for line in self.calls.read_text().splitlines() if "-X POST" in line]
        return [line.split(" -f state=")[1].split()[0] for line in self.posted]

    def test_a_verdict_is_posted_and_never_as_a_pass(self):
        held = "an exemption covers it, but a change from a fork needs a maintainer - comment /lydite clear"
        self.assertLessEqual(len(held), 140)
        for state, posted, description in (("success", "pending", held), ("pending", "pending", "the verdict"),
                                           ("failure", "failure", "the verdict")):
            with self.subTest(state=state):
                self.assertEqual(self.post(state), [posted])
                self.assertEqual(self.posted, [
                    f"gh api -X POST repos/acme/app/statuses/{HEAD} -f state={posted} -f context=lydite/referral "
                    f"-f description={description} -f target_url={self.URL} --silent"])

    def test_a_referral_replaces_no_verdict(self):
        for standing in ("success", "failure", "pending"):
            for state in ("success", "pending"):
                with self.subTest(standing=standing, state=state):
                    self.assertEqual(self.post(state, standing), [])

    def test_a_failed_gate_replaces_any_other_verdict(self):
        for standing in ("success", "pending", "error"):
            with self.subTest(standing=standing):
                self.assertEqual(self.post("failure", standing), ["failure"])
        self.assertEqual(self.post("failure", "failure"), [])

    def test_a_referral_replaces_an_error_which_nothing_can_clear(self):
        self.assertEqual(self.post("pending", "error"), ["pending"])

    def test_a_comment_naming_another_commit_gets_no_referral_to_clear(self):
        for comment, posted in ((f"/lydite clear {HEAD[:7]}", []), (f"/lydite  clear {HEAD[:39]} please\r\nmore", []),
                                (f"/lydite clear\u00a0{HEAD[:7]}", []), ("/lydite clear " + "b" * 40, []),
                                (f"/lydite clear {HEAD}\r\n", ["pending"]), ("/lydite clear \r\nlike bbbbbbb", ["pending"]),
                                (f"/lydite clear {HEAD.upper()}", ["pending"]),
                                ("/lydite clear", ["pending"]), ("/lydite exempt docs", ["pending"])):
            with self.subTest(comment=comment):
                self.assertEqual(self.post("pending", comment=comment), posted)
        self.assertEqual(self.post("failure", comment=f"/lydite clear {HEAD[:7]}"), ["failure"])

    def test_a_run_whose_gate_failed_records_no_clearance(self):
        """Another run can replace the failure before `lydite` reads it."""
        self.stub("lydite", 'touch "$RUNNER_TEMP/lydite-status.json"')
        for verdict, recorded in (("failure", False), ("pending", True), ("success", True), ("", True)):
            with self.subTest(verdict=verdict):
                self.output.write_text("")
                done = self.run_step(by_id(self.steps, "clearance"), DIR=".", BASE_BRANCH="main", VERDICT=verdict)
                self.assertEqual((done.returncode == 0, self.outputs()), (recorded, {"rendered": "true"} if recorded else {}))

    def test_the_verdict_is_decided_before_the_comment_is_answered(self):
        names = [step.get("id") or step.get("uses", "").split("@")[0] for step in self.steps]
        # A step added here runs beside a write token, so each one is named.
        self.assertEqual(names[:7], ["pr", "actions/checkout", "lydite/actions/setup", "fork",
                                     "lydite/actions/review", "verdict", "clearance"])
        self.assertEqual(self.steps[3]["if"], "steps.pr.outputs.fork == 'true'")
        for step in self.steps[4:6]:
            self.assertEqual(step["if"], "steps.fork.outputs.base != ''")
        # `clearance` reads the file at its own path as a clearance to publish.
        self.assertNotIn(self.steps[4]["with"]["status-out"].split("/")[-1], self.steps[6]["run"])

    def test_the_fork_tree_is_given_no_credential_and_is_no_evidence(self):
        self.assertIs(self.steps[1]["with"]["persist-credentials"], False)
        self.assertNotIn("reports", self.steps[4]["with"])
        self.assertTrue(self.steps[4]["with"]["event"].endswith("/lydite-fork-event.json"))

    def test_a_fork_is_told_from_a_branch_of_this_repository(self):
        for head, fork in (("mallory/app", "true"), (None, "true"), ("acme/app", "false")):
            with self.subTest(head=head):
                self.output.write_text("")
                (self.tmp / "pull.json").write_text(json.dumps({
                    "head": {"repo": head and {"full_name": head}},
                    "base": {"ref": "main", "repo": {"full_name": "acme/app"}}}))
                self.stub("gh", f'jq -r "$4" "{self.tmp}/pull.json"')
                self.assertEqual(self.run_step(self.steps[0], REPO="acme/app", NUMBER="7").returncode, 0)
                self.assertEqual(self.outputs(), {"base-branch": "main", "fork": fork})


if __name__ == "__main__":
    unittest.main()
