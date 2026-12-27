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

    def test_no_artifact_is_unpacked_over_the_installed_binary(self):
        paths = [s["with"]["path"] for s in self.steps() if "download-artifact@" in s.get("uses", "")]
        self.assertTrue(paths)
        for path in paths:
            self.assertNotEqual(path.rstrip("/"), "${{ runner.temp }}")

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

    def comment(self, *users, me=None):
        """Runs the fallback comment step over a pull request whose comments open with the marker."""
        marker = "<!-- lydite:results -->"
        page = self.tmp / "comments.json"
        page.write_text(json.dumps([
            {"id": number, "body": f"{marker}\nverdict", "user": user}
            for number, user in enumerate(users, 1)
        ]))
        # A workflow or app token is refused `gh api user`, with the error body on stdout.
        whoami = f'echo "{me}"; exit' if me else """echo '{"message":"Forbidden"}'; exit 1"""
        self.stub("gh", f'[ "$2" = user ] && {{ {whoami}; }}\n'
                  'while [ $# -gt 0 ]; do [ "$1" = --jq ] && '
                  f'exec jq -r "$2" "{page}"; shift; done')
        body = self.temp / "lydite-comment.md"
        body.write_text(f"{marker}\nverdict\n")
        step = next(s for s in action_steps("publish/action.yml") if "-X PATCH" in s.get("run", ""))
        done = self.run_step(step, BODY_FILE=str(body), NUMBER="7", REPO="acme/app")
        self.assertEqual(done.returncode, 0, done.stderr)
        return self.calls.read_text()

    def test_the_standing_comment_edited_is_the_bots_not_a_users(self):
        calls = self.comment({"type": "User"}, {"type": "Bot"})
        self.assertIn("-X PATCH repos/acme/app/issues/comments/2 ", calls)

    def test_a_users_comment_opening_with_the_marker_is_left_alone(self):
        calls = self.comment({"type": "User", "login": "stranger"})
        self.assertNotIn("-X PATCH", calls)
        self.assertIn("-X POST repos/acme/app/issues/7/comments", calls)

    def test_the_standing_comment_of_a_personal_token_is_its_own_users(self):
        calls = self.comment({"type": "User", "login": "stranger"},
                             {"type": "User", "login": "owner"}, me="owner")
        self.assertIn("-X PATCH repos/acme/app/issues/comments/2 ", calls)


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


FORK_SOURCE = {"status": "context", "label": "source", "value": "reported by the fork's own run, not verified"}


class ForkPublish(Case):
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

    def answer(self, document):
        path = self.tmp / "answer.json"
        path.write_text(json.dumps(document))
        self.stub("gh", f'case "$*" in *"-X POST"*) ;; *) cat "{path}" ;; esac')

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

    RELEASE = {"sha": "d" * 40, "ref": "release"}

    def post(self, *pulls, state="pending", number="7", changed="false", standing=(), unreadable=False):
        """Runs the status step over a listing that gh prints as one JSON array per page.

        `standing` is the contexts at success on the head. `unreadable` makes reading them fail, and
        the step with it.
        """
        self.calls.write_text("")
        self.output.write_text("")
        listing = self.tmp / "listing.json"
        listing.write_text("".join(json.dumps([pull]) for pull in pulls) or "[]")
        statuses = self.tmp / "statuses.json"
        statuses.write_text(json.dumps({"statuses": [{"context": context, "state": "success"}
                                                     for context in standing]}))
        self.stub("gh", f"""case "$*" in
          *"-X POST"*) ;;
          *"repos/acme/app/pulls?"*) cat "{listing}" ;;
          *"repos/acme/app/commits/{HEAD}/status?"*) cat "{statuses}"; exit {int(unreadable)} ;;
          *) exit 64 ;;
        esac""")
        status = self.temp / "status.json"
        status.unlink(missing_ok=True)
        if number:
            status.write_text(json.dumps({"sha": HEAD, "state": state, "context": "lydite/referral",
                                          "description": "the verdict"}))
        done = self.run_step(by_id(self.steps, "status"), REPO="acme/app", NUMBER=number, HEAD_SHA=HEAD,
                             DEFAULT_BRANCH="main", STATUS_FILE=str(status), EXEMPTIONS_CHANGED=changed)
        self.assertEqual(done.returncode != 0, unreadable, done.stderr)
        return [line for line in self.calls.read_text().splitlines() if "-X POST" in line]

    def assert_posted(self, posts, state, description):
        self.assertEqual(len(posts), 1, posts)
        self.assertIn(f"-X POST repos/acme/app/statuses/{HEAD} -f state={state} "
                      f"-f context=lydite/referral -f description={description}", posts[0])

    def test_the_verdict_is_posted_to_the_head(self):
        for state in ("success", "pending", "failure"):
            with self.subTest(state=state):
                self.assert_posted(self.post(self.pull(), state=state), state, "the verdict")
                self.assertEqual(self.outputs()["posted"], "true")

    def test_a_head_also_open_into_another_branch_is_never_given_a_pass(self):
        # Another branch name, or another fork, can carry the same commit.
        elsewhere = {"sha": HEAD, "repo": {"full_name": "another/app"}}
        for other in (self.pull(number=8, base=self.RELEASE),
                      self.pull(number=8, base=self.RELEASE, head=elsewhere)):
            for state, posted, description in (
                ("success", "pending", "also open into"),
                ("pending", "pending", "the verdict"),
                ("failure", "failure", "the verdict"),
            ):
                with self.subTest(other=other, state=state):
                    self.assert_posted(self.post(self.pull(), other, state=state), posted, description)
                    self.assertEqual(self.outputs()["posted"], "true")
                    self.assertEqual(self.outputs()["elsewhere"], "true")

    def test_a_pass_from_exemptions_that_changed_since_is_held(self):
        for state, posted, description in (
            ("success", "pending", "exemptions changed since this branched"),
            ("pending", "pending", "the verdict"),
            ("failure", "failure", "the verdict"),
        ):
            with self.subTest(state=state):
                self.assert_posted(self.post(self.pull(), state=state, changed="true"), posted, description)
                self.assertEqual(self.outputs()["posted"], "true")

    def test_updating_the_branch_is_not_suggested_when_it_would_not_release_the_pass(self):
        other = self.pull(number=8, base=self.RELEASE)
        self.assert_posted(self.post(self.pull(), other, state="success", changed="true"),
                           "pending", "also open into")

    def test_another_commits_pull_request_does_not_hold_a_pass(self):
        other = self.pull(number=8, base=self.RELEASE,
                          head={"sha": "c" * 40, "repo": {"full_name": "someone/app"}})
        self.assert_posted(self.post(self.pull(), other, state="success"), "success", "the verdict")

    def test_a_head_open_only_into_another_branch_waits_and_nothing_else_is_published(self):
        # With no number, the run found no pull request to measure. With one, it was retargeted since.
        for number in ("", "7"):
            with self.subTest(number=number):
                posts = self.post(self.pull(base=self.RELEASE), state="success", number=number)
                self.assert_posted(posts, "pending", "also open into")
                self.assertNotIn("posted", self.outputs())
        for step in self.steps:
            if step.get("id") not in ("pr", "status"):
                self.assertIn(step["if"], ("steps.pr.outputs.number != ''",
                                           "steps.status.outputs.posted == 'true'"))

    def test_no_verdict_is_posted_once_the_pull_request_has_moved(self):
        moved = self.pull(head={"sha": "c" * 40, "repo": {"full_name": "someone/app"}})
        for pulls in ([], [moved], [self.pull(number=8)]):
            with self.subTest(pulls=pulls):
                self.assertEqual(self.post(*pulls), [])
                self.assertNotIn("posted", self.outputs())
        self.post(self.pull())
        self.assertIn("state=open", self.calls.read_text())

    CLEARED = ("lydite/clearance", "lydite/referral")

    def test_a_cleared_commit_is_not_made_pending_again(self):
        other = self.pull(number=8, base=self.RELEASE)
        for name, pulls, options in (
            ("referred", [self.pull()], {"state": "pending"}),
            ("open elsewhere", [self.pull(), other], {"state": "success"}),
            ("exemptions changed", [self.pull()], {"state": "success", "changed": "true"}),
        ):
            with self.subTest(name):
                self.assertEqual(self.post(*pulls, standing=self.CLEARED, **options), [])
                self.assertEqual(self.outputs(), {"posted": "true", "elsewhere": str(len(pulls) > 1).lower()})
        with self.subTest("open only elsewhere"):
            self.assertEqual(self.post(other, number="", standing=self.CLEARED), [])
            self.assertEqual(self.outputs(), {})

    def test_an_earlier_pass_is_not_a_clearance(self):
        self.assert_posted(self.post(self.pull(), standing=["lydite/referral"]), "pending", "the verdict")

    def test_a_failure_is_posted_over_a_clearance(self):
        self.assert_posted(self.post(self.pull(), state="failure", standing=self.CLEARED),
                           "failure", "the verdict")

    def test_a_clearance_that_cannot_be_read_fails_the_step(self):
        for standing in ((), self.CLEARED):
            with self.subTest(standing=standing):
                self.assertEqual(self.post(self.pull(), standing=standing, unreadable=True), [])
                self.assertEqual(self.outputs(), {})

    def gather(self, artifacts, elsewhere="false"):
        source = self.tmp / "artifacts"
        for name, files in artifacts.items():
            for file, content in files.items():
                path = source / name / file
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content)
        # gh run download <id> --repo <repo> --name <name> --dir <dir>
        self.stub("gh", f'[ -d "{source}/$7" ] || exit 1; cp -R "{source}/$7/." "$9"')
        reports = self.work / ".lydite-reports"
        reports.mkdir()
        (reports / "review.json").write_text('{"command": "review", "verdict": "refer"}')
        (reports / "committed.json").write_text('{"command": "review", "verdict": "pass"}')
        out = self.temp / "reports"
        done = self.run_step(by_id(self.steps, "gather"), REPO="acme/app", RUN_ID="1", DIR=".",
                             REPORTS=str(out), ELSEWHERE=elsewhere)
        self.assertEqual(done.returncode, 0, done.stderr)
        return out

    def test_the_referral_section_is_never_the_forks(self):
        forged = json.dumps({"command": "review", "Command": "review", "verdict": "pass"})
        out = self.gather({
            "lydite-reports-referral": {"review.json": forged},
            "lydite-reports-scan": {"scan.json": forged, "review.json": forged, "scan/gosec.log": "log"},
            "lydite-reports-anything": {"x.json": forged},
        })
        read = {
            str(path.relative_to(out)): json.loads(path.read_text()) for path in out.glob("*/*.json")
        }
        self.assertEqual(read, {
            "lydite-reports-referral/review.json": {"command": "review", "verdict": "refer"},
            "lydite-reports-scan/scan.json": {"command": "scan", "verdict": "pass", "rows": [FORK_SOURCE]},
        })
        self.assertTrue((out / "lydite-reports-scan/scan/gosec.log").is_file())

    def scan_document(self, document):
        out = self.gather({"lydite-reports-scan": {"scan.json": json.dumps(document)}})
        return json.loads((out / "lydite-reports-scan/scan.json").read_text())

    def test_the_forks_rows_follow_the_row_saying_they_are_unverified(self):
        rows = [{"status": "pass", "label": "gosec"}, {"status": "fail", "label": "biome"}]
        self.assertEqual(self.scan_document({"rows": rows})["rows"], [FORK_SOURCE, *rows])

    def test_only_the_keys_lydite_writes_reach_the_document(self):
        kept = {"verdict": "pass", "exit": 0, "duration_ms": 1, "findings": [], "crashed": [], "ruleset": {}}
        document = self.scan_document({**kept, "rows": [], "Rows": [], "ROWS": [], "Verdict": "fail", "other": 1})
        self.assertEqual(document, {**kept, "command": "scan", "rows": [FORK_SOURCE]})

    def test_rows_that_are_not_a_list_leave_only_the_unverified_row(self):
        for rows in ("x", 1, {"a": {}}, None):
            with self.subTest(rows=rows):
                self.setUp()
                self.assertEqual(self.scan_document({"rows": rows})["rows"], [FORK_SOURCE])

    def test_a_report_that_never_arrived_or_does_not_parse_leaves_an_empty_section(self):
        out = self.gather({"lydite-reports-test": {"test.json": "not json"}})
        for name in ("scan", "test", "mutation"):
            directory = out / f"lydite-reports-{name}"
            self.assertTrue(directory.is_dir())
            self.assertEqual(list(directory.glob("*.json")), [])

    def test_a_run_that_may_be_another_bases_leaves_every_section_but_the_referral_empty(self):
        out = self.gather({"lydite-reports-scan": {"scan.json": "{}"}}, elsewhere="true")
        self.assertNotIn("run download", self.calls.read_text())
        for name in ("scan", "test", "mutation"):
            self.assertEqual(list((out / f"lydite-reports-{name}").iterdir()), [])
        self.assertTrue((out / "lydite-reports-referral/review.json").is_file())

    def test_a_directory_named_like_a_report_is_removed_whole(self):
        out = self.gather({"lydite-reports-scan": {"scan.json": "{}", "x.json/y": "y"}})
        self.assertFalse((out / "lydite-reports-scan/x.json").exists())
        self.assertTrue((out / "lydite-reports-scan/scan.json").is_file())

    def test_the_fork_tree_is_never_given_a_credential(self):
        checkout = next(s for s in self.steps if "actions/checkout@" in s.get("uses", ""))
        self.assertIs(checkout["with"]["persist-credentials"], False)

    def test_no_evidence_from_the_fork_reaches_the_referral(self):
        review = next(s for s in self.steps if "review@" in s.get("uses", ""))
        self.assertNotIn("reports", review["with"])


if __name__ == "__main__":
    unittest.main()
