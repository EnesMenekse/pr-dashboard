import json
import threading
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone

import server

ME = "me"
server.JIRA_NAME = MY_NAME = "Ada Dev"
server.AUTOMATION_REPOS = {"api", "web", "worker", "admin"}
server.JIRA_ROBOTS = {"Automation for Jira", "Bot"}
ALI = {"login": "ali", "__typename": "User"}
MINE = {"login": ME, "__typename": "User"}
BOT = {"login": "ci-bot", "__typename": "Bot"}


def pr(**over):
    base = {
        "number": 1, "title": "SD-1 | Fix it", "url": "https://github.com/o/r/pull/1", "isDraft": False,
        "headRefName": "feature/SD-1", "mergeable": "MERGEABLE", "reviewDecision": "REVIEW_REQUIRED",
        "repository": {"nameWithOwner": "o/worker", "name": "worker"},
        "reviewRequests": {"nodes": []}, "latestOpinionatedReviews": {"nodes": []}, "reviews": {"nodes": []},
        "reviewThreads": {"totalCount": 0, "nodes": []}, "comments": {"nodes": []}, "commits": checks(), "history": history({}),
    }
    base.update(over)
    return base


def run(name, conclusion, at="2026-11-19T10:00:00Z", workflow="CI"):
    return {"__typename": "CheckRun", "name": name, "conclusion": conclusion,
            "status": "COMPLETED" if conclusion else "QUEUED", "startedAt": at,
            "checkSuite": {"workflowRun": {"workflow": {"name": workflow}}}}


def checks(*runs, total=None):
    return {"nodes": [{"commit": {"committedDate": "2026-11-19T10:00:00Z", "statusCheckRollup": {
        "contexts": {"totalCount": len(runs) if total is None else total, "nodes": list(runs)}}}}]}


def history(*commits):
    """Commits oldest first; each maps smoke/auto to a state. The first is made at 10:00Z, then one per hour."""
    def status(state):
        return state and {"state": state, "createdAt": "2026-11-19T12:30:00Z", "description": "note"}
    return {"nodes": [{"commit": {"committedDate": f"2026-11-19T{10 + i}:00:00Z", "status": c and {
        "smoke": status(c.get("smoke")), "auto": status(c.get("auto"))}}} for i, c in enumerate(commits)]}


def review(author, state, at, body=""):
    return {"author": author, "state": state, "submittedAt": at, "body": body}


def comment(author, at, body="text"):
    return {"author": author, "createdAt": at, "body": body}


def snap(**over):
    base = {"key": "SD-1", "jira_ok": True, "jira_status": "In Review", "issue_title": None,
            "manual_test": {"result": "PASS", "at": "2026-11-19T14:00:00.000+0300"},
            "manual_checks_pending": 0, "jira_gate": None, "last_other_comment": None,
            "vision_ok": True, "vision": {"found": False, "request_type": None, "status": None, "created_at": None}}
    base.update(over)
    return base


def vision(kind):
    return {"found": True, "request_type": kind, "status": "terminated", "created_at": "1795077575"}


class Ci(unittest.TestCase):
    def state(self, *runs, **kw):
        c = server.ci_check(pr(commits=checks(*runs, **kw)))
        return c["state"], c["label"]

    def test_the_latest_run_decides(self):
        old, new = "2026-11-19T10:00:00Z", "2026-11-19T11:00:00Z"
        self.assertEqual(self.state(run("lint", "CANCELLED", old), run("lint", "SUCCESS", new)), ("pass", "Geçti"))
        self.assertEqual(self.state(run("lint", "SUCCESS", old), run("lint", "FAILURE", new)), ("fail", "1 kırık"))

    def test_same_name_in_another_workflow_does_not_hide_a_failure(self):
        self.assertEqual(self.state(run("build", "SUCCESS", workflow="A"), run("build", "FAILURE", workflow="B")),
                         ("fail", "1 kırık"))

    def test_a_queued_rerun_replaces_the_old_result(self):
        self.assertEqual(self.state(run("unit", "FAILURE"), run("unit", None, at=None)), ("wait", "1 bekliyor"))

    def test_unread_checks_are_not_reported_as_passed(self):
        self.assertEqual(self.state(run("unit", "SUCCESS"), total=120)[0], "unknown")

    def test_a_required_check_that_never_reported_is_waited_for(self):
        c = server.ci_check(pr(commits=checks(run("unit", "SUCCESS")), required=["unit", "Vision", "qa/smoke"]))
        self.assertEqual((c["state"], c["label"]), ("wait", "1 bekliyor"))
        self.assertIn("Vision", c["detail"])
        self.assertEqual(server.ci_check(pr(commits=checks(run("unit", "SUCCESS")), required=["unit"]))["state"], "pass")

    def test_required_checks_are_read_once_and_a_failure_is_not_kept(self):
        server._required.clear()
        with mock.patch.object(server, "run", side_effect=[RuntimeError("down"), '["unit"]\n']) as call:
            self.assertEqual(server.required_checks("o/r", "main"), [])
            self.assertEqual(server.required_checks("o/r", "main"), ["unit"])
            self.assertEqual(server.required_checks("o/r", "main"), ["unit"])
        self.assertEqual(call.call_count, 2)


class Review(unittest.TestCase):
    def check(self, *opinions, **over):
        return server.review_check(pr(latestOpinionatedReviews={"nodes": list(opinions)}, **over), ME)

    def test_bot_approval_does_not_count(self):
        bot = review(BOT, "APPROVED", "2026-11-19T10:00:00Z")
        self.assertEqual(self.check(bot)["state"], "fail")
        self.assertEqual(self.check(bot, reviewDecision="APPROVED")["label"], "Sadece bot")

    def test_human_verdicts(self):
        at = "2026-11-19T10:00:00Z"
        self.assertEqual(self.check(review(ALI, "APPROVED", at), reviewDecision="APPROVED")["state"], "pass")
        self.assertEqual(self.check(review(ALI, "APPROVED", at))["label"], "Onay eksik")
        self.assertIn("ali", self.check(review(ALI, "CHANGES_REQUESTED", at))["detail"])


class Comments(unittest.TestCase):
    def state(self, **over):
        return server.comment_check(pr(**over), ME)["state"]

    def test_a_human_comment_after_mine_needs_an_answer(self):
        self.assertEqual(self.state(comments={"nodes": [comment(MINE, "2026-11-19T10:00:00Z"),
                                                        comment(ALI, "2026-11-19T11:00:00Z")]}), "fail")
        self.assertEqual(self.state(comments={"nodes": [comment(ALI, "2026-11-19T10:00:00Z"),
                                                        comment(MINE, "2026-11-19T11:00:00Z")]}), "pass")

    def test_review_body_counts_until_i_reply_or_they_approve(self):
        said = review(ALI, "COMMENTED", "2026-11-19T10:00:00Z", "why?")
        self.assertEqual(self.state(reviews={"nodes": [said]}), "fail")
        replied = review(MINE, "COMMENTED", "2026-11-19T11:00:00Z")
        self.assertEqual(self.state(reviews={"nodes": [said, replied]}), "pass")
        approved = review(ALI, "APPROVED", "2026-11-19T11:00:00Z")
        self.assertEqual(self.state(reviews={"nodes": [said, approved]},
                                    latestOpinionatedReviews={"nodes": [approved]}), "pass")

    def test_open_thread_waits_for_whoever_spoke_last(self):
        thread = lambda who: {"totalCount": 1, "nodes": [{"isResolved": False, "comments": {"nodes": [comment(who, "2026-11-19T10:00:00Z")]}}]}
        self.assertEqual(self.state(reviewThreads=thread(ALI)), "fail")
        self.assertEqual(self.state(reviewThreads=thread(MINE)), "wait")

    def test_an_approved_pr_needs_no_answer(self):
        thread = {"totalCount": 1, "nodes": [{"isResolved": False, "comments": {"nodes": [comment(ALI, "2026-11-19T10:00:00Z")]}}]}
        approved = {"nodes": [review(ALI, "APPROVED", "2026-11-19T09:00:00Z")]}
        c = server.comment_check(pr(reviewThreads=thread, reviewDecision="APPROVED", latestOpinionatedReviews=approved), ME)
        self.assertEqual((c["state"], c["label"]), ("pass", "Onaylı"))
        self.assertEqual(self.state(reviewThreads=thread, latestOpinionatedReviews=approved), "fail")
        self.assertEqual(self.state(reviewThreads=thread, reviewDecision="CHANGES_REQUESTED", latestOpinionatedReviews=approved), "fail")


    def test_unread_threads_are_not_reported_as_answered(self):
        self.assertEqual(self.state(reviewThreads={"totalCount": 60, "nodes": []}), "unknown")


class Sources(unittest.TestCase):
    def setUp(self):
        clock = mock.patch.object(server.time, "monotonic", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.now = 1000.0
        self.reads, self.outcome = [], ["data"]
        self.source = server.Source(self.read, 10)

    def read(self, full):
        self.reads.append(full)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome

    def get(self):
        result = self.source.get()
        self.source.thread.join()
        return result

    def test_many_pages_share_one_read_per_interval(self):
        for _ in range(12):
            self.assertEqual(self.get()[0], ["data"])
        self.now += 9
        self.get()
        self.assertEqual(len(self.reads), 1)
        self.now += 1
        self.get()
        self.assertEqual(len(self.reads), 2)

    def test_a_full_read_comes_first_and_then_every_five_minutes(self):
        for step in (0, 10, 10, server.FULL_EVERY):
            self.now += step
            self.get()
        self.assertEqual(self.reads, [True, False, False, True])

    def test_a_failed_full_read_is_full_again(self):
        self.outcome = RuntimeError("down")
        self.get()
        self.outcome = ["data"]
        self.now += server.RETRY_EVERY
        self.get()
        self.assertEqual(self.reads, [True, True])

    def test_a_failure_keeps_the_last_data_waits_longer_and_recovers(self):
        first = self.get()
        self.outcome = RuntimeError("rate limit")
        self.now += 10
        self.get()
        self.assertEqual(self.get(), (["data"], first[1], "rate limit"))
        self.now += 10
        self.get()
        self.assertEqual(len(self.reads), 2)
        self.outcome = ["new"]
        self.now += server.RETRY_EVERY
        self.get()
        self.assertEqual((self.get()[0], self.get()[2]), (["new"], None))

    def test_a_first_failure_is_returned_not_hidden(self):
        self.outcome = RuntimeError("down")
        self.assertEqual(self.get(), (None, None, "down"))


class GitHubReads(unittest.TestCase):
    def setUp(self):
        server._github.update(marks={}, prs={})
        self.addCleanup(server._github.update, marks={}, prs={})
        mock.patch.object(server, "github_login", return_value=ME).start()
        self.details = mock.patch.object(server, "read_details", side_effect=lambda ids: {i: {"id": i} for i in ids}).start()
        self.addCleanup(mock.patch.stopall)

    def read(self, full=False, **marks):
        with mock.patch.object(server, "search_marks", return_value=marks):
            return [p["id"] for p in server.read_prs(full)], self.details.call_args.args[0]

    def test_only_changed_pull_requests_are_read(self):
        self.assertEqual(self.read(a=1, b=1), (["a", "b"], ["a", "b"]))
        self.assertEqual(self.read(a=1, b=1), (["a", "b"], []))
        self.assertEqual(self.read(a=1, b=2, c=1), (["a", "b", "c"], ["b", "c"]))
        self.assertEqual(self.read(b=2, c=1), (["b", "c"], []))
        self.assertEqual(self.read(full=True, b=2, c=1), (["b", "c"], ["b", "c"]))

    def test_a_failed_read_does_not_swallow_the_change(self):
        self.read(a=1)
        self.details.side_effect = RuntimeError("down")
        with self.assertRaises(RuntimeError):
            self.read(a=2)
        self.details.side_effect = lambda ids: {i: {"id": i} for i in ids}
        self.assertEqual(self.read(a=2), (["a"], ["a"]))

    def test_a_pull_request_closed_in_between_is_left_out(self):
        self.details.side_effect = lambda ids: {}
        self.assertEqual(self.read(a=1)[0], [])

    def test_every_search_page_is_read(self):
        def page(ids, more, cursor):
            return json.dumps({"data": {"search": {"pageInfo": {"hasNextPage": more, "endCursor": cursor},
                                                   "nodes": [{"id": i} for i in ids]}}})
        with mock.patch.object(server, "run", side_effect=[page("ab", True, "c1"), page("c", False, None)]) as call:
            self.assertEqual(list(server.search_marks()), ["a", "b", "c"])
        self.assertNotIn("after=c1", call.call_args_list[0].args[0])
        self.assertIn("after=c1", call.call_args_list[1].args[0])

    def test_a_rate_limit_is_explained(self):
        self.assertIn("kota", server.failure_text("", "gh: API rate limit exceeded for user ID 1."))


def text(value, *marks):
    return {"type": "text", "text": value, "marks": [{"type": m} for m in marks]}


def doc(*blocks):
    return {"type": "doc", "version": 1, "content": list(blocks)}


def para(*nodes):
    return {"type": "paragraph", "content": list(nodes)}


def jira_comment(at, body, name=MY_NAME, account="atlassian"):
    return {"created": f"2026-11-{at}.000+0300", "author": {"displayName": name, "accountType": account}, "body": body}


def report(at, result):
    """The shape the manual-tester plugin posts."""
    return jira_comment(at, doc(
        para(text("📊 "), text("Shared HTML Report", "strong"), text(": https://example.test/r")),
        para(text("Result", "strong"), text(f": {result}\n"), text("AC evidence", "strong"), text(": 4/7")),
        {"type": "bulletList", "content": [{"type": "listItem", "content": [
            para(text("Result", "strong"), text(": not attempted (no base target)"))]}]},
        {"type": "rule"},
        para(text("Posted by ", "em"), text("manual-tester", "code"), text(" agent · "), text("testedByAgent", "code"))))


def manual_alert(at, n):
    return jira_comment(at, doc({"type": "panel", "attrs": {"panelType": "warning"}, "content": [
        para(text("Manual check required before Ready To Test", "strong"), text(f": {n} case(s) the agent cannot run are waiting for a person."))]}))


def automation(at, message):
    return jira_comment(at, doc(para(text("Hey "), {"type": "mention", "attrs": {"text": "@Ada"}}), para(text(message))), "Automation for Jira", "app")


NOT_TESTED = "This task cannot be moved to Testing because no Dev Test has been executed by the Manual Tester Agent."


class Jira(unittest.TestCase):
    def entry(self, *comments, status="In Review"):
        return server.jira_entry({"summary": "Title", "status": {"name": status}}, sorted(comments, key=lambda c: c["created"], reverse=True))

    def result(self, *comments):
        return self.entry(*comments)["manual_test"]["result"]

    def test_report_results(self):
        counts = " — 4 passed, 0 failed, 0 blocked, 0 mocked (6 total)"
        for word in ("PASS", "FAIL", "BLOCKED", "WORKFLOW-FAIL"):
            self.assertEqual(self.result(report("20T10:00:00", word + counts)), word)
        self.assertEqual(self.result(report("20T10:00:00", "NOT APPLICABLE")), "NOT APPLICABLE")
        self.assertEqual(self.result(), "NONE")

    def test_report_counts(self):
        counts = lambda text: self.entry(report("20T10:00:00", text))["manual_counts"]
        self.assertEqual(counts("PASS — 4 passed, 0 failed, 0 blocked, 1 mocked (7 total)"),
                         {"pass": 4, "fail": 0, "blocked": 0, "mocked": 1, "untested": 2})
        self.assertIsNone(counts("NOT APPLICABLE"))
        self.assertIsNone(self.entry()["manual_counts"])
        newer = [report("19T10:00:00", "FAIL — 1 passed, 2 failed, 0 blocked, 0 mocked (3 total)"),
                 report("20T10:00:00", "PASS — 3 passed, 0 failed, 0 blocked, 0 mocked (3 total)")]
        self.assertEqual(self.entry(*newer)["manual_counts"]["pass"], 3)

    def test_the_newest_report_decides_and_gives_the_time(self):
        entry = self.entry(report("19T10:00:00", "BLOCKED"), report("20T10:00:00", "PASS"))
        self.assertEqual(entry["manual_test"], {"result": "PASS", "at": "2026-11-20T10:00:00.000+0300"})

    def test_other_comments_that_say_result_are_not_reports(self):
        rca = jira_comment("21T10:00:00", doc(para(text("Result:", "strong"), text(" There is a defect in the code."))), "Ziya")
        score = jira_comment("21T11:00:00", doc(para(text("Result: PASS"))), "Bot")
        self.assertEqual(self.result(rca, score), "NONE")

    def test_own_note_that_no_manual_test_is_needed(self):
        def note(at, **who):
            return jira_comment(at, doc(para(text("Manual test is not needed for this task.", "strong")), para(text("No file under src/ changes."))), **who)
        self.assertEqual(self.entry(note("24T11:55:00"))["manual_test"], {"result": "NOT NEEDED", "at": "2026-11-24T11:55:00.000+0300"})
        titled = {"type": "heading", "attrs": {"level": 1}, "content": [text("NOT REQUIRED | SD-1 | 2026-12-02 16:01")]}
        self.assertEqual(self.result(jira_comment("24T11:55:00", doc(titled, para(text("Local QA: 7 passed."))))), "NOT NEEDED")
        self.assertEqual(self.result(note("24T11:55:00", name="Hasan")), "NONE")
        self.assertEqual(self.result(jira_comment("24T11:55:00", doc(para(text("Who says manual test is not needed?"))))), "NONE")
        self.assertEqual(self.result(report("20T10:00:00", "FAIL"), note("24T11:55:00")), "FAIL")
        self.assertIn("Testing", self.entry(automation("19T10:00:00", NOT_TESTED), note("24T11:55:00"))["jira_gate"])

    def test_manual_checks_wait_until_a_newer_report(self):
        waiting = [report("18T15:54:00", "PASS"), manual_alert("18T15:55:00", 2)]
        self.assertEqual(self.entry(*waiting)["manual_checks_pending"], 2)
        self.assertEqual(self.entry(*waiting, report("19T13:00:00", "PASS"))["manual_checks_pending"], 0)

    def test_a_blocked_move_to_testing(self):
        gate = lambda *comments, **kw: self.entry(*comments, **kw)["jira_gate"]
        blocked = automation("19T10:00:00", NOT_TESTED)
        self.assertIn("Testing", gate(blocked))
        self.assertIsNone(gate(blocked, report("19T12:00:00", "PASS")))
        self.assertIsNone(gate(blocked, status="UAT"))
        for status in ("IN TESTING", "Awaiting Release"):
            self.assertIsNone(gate(blocked, status=status))
        self.assertIsNone(gate(automation("19T10:00:00", "this [Medium] priority issue is still on Pool.")))
        self.assertIsNone(gate(jira_comment("19T10:00:00", doc(para(text(NOT_TESTED))), "Ali")))

    def test_automation_is_running_between_its_two_comments(self):
        def atlas(at, word):
            return jira_comment(at, doc({"type": "panel", "attrs": {"panelType": "info"}, "content": [
                para(text("Test Automation", "strong")), para(text(f"Automation {word}: "), text("Console", "link"))]}), "Bot")
        started = atlas("20T18:05:00", "Started")
        self.assertEqual(self.entry(started)["automation_started"], "2026-11-20T18:05:00.000+0300")
        self.assertIsNone(self.entry(started, atlas("20T18:20:00", "Finished"))["automation_started"])
        self.assertIsNone(self.entry()["automation_started"])

    def test_the_last_comment_is_a_persons(self):
        said = jira_comment("18T10:00:00", doc(para(text("could you pls update test cases"))), "Hasan")
        robots = [automation("19T10:00:00", "note"), jira_comment("19T11:00:00", doc(para(text("jury-score-v1"))), "Bot"),
                  jira_comment("19T12:00:00", doc(para(text("🔎 Root-Cause Analysis (AI)"))), "Ziya"),
                  jira_comment("19T13:00:00", doc(para(text("mine")))), report("19T14:00:00", "PASS")]
        self.assertEqual(self.entry(said, *robots)["last_other_comment"],
                         {"author": "Hasan", "at": "2026-11-18T10:00:00.000+0300", "excerpt": "could you pls update test cases"})
        self.assertIsNone(self.entry(*robots)["last_other_comment"])

    def test_unknown_document_parts_are_read_as_text(self):
        body = doc({"type": "codeBlock"}, para(text("a"), {"type": "hardBreak"}, {"type": "inlineCard", "attrs": {"url": "https://x.test"}}),
                   {"type": "mediaSingle", "content": [{"type": "media", "attrs": {"id": "1"}}]})
        self.assertEqual(server.adf_text(body).split(), ["a", "https://x.test"])


class JiraReads(unittest.TestCase):
    def setUp(self):
        server._jira.clear()
        self.addCleanup(server._jira.clear)
        mock.patch.object(server, "_last_keys", ["SD-000", "SD-1", "SD-2"]).start()
        self.updated = {"SD-1": "1", "SD-2": "1"}
        self.asked = []
        mock.patch.object(server, "jira_call", side_effect=self.call).start()
        self.addCleanup(mock.patch.stopall)

    def call(self, path, body=None):
        if path == "/issue/bulkfetch":
            return {"issues": [{"key": k, "fields": {"summary": k, "status": {"name": "UAT"}, "updated": u}} for k, u in self.updated.items()]}
        self.asked.append(path.split("/")[2])
        return {"comments": []}

    def test_comments_are_read_only_for_changed_issues(self):
        server.read_jira(True)
        self.assertEqual(sorted(self.asked), ["SD-1", "SD-2"])
        self.asked.clear()
        server.read_jira(False)
        self.assertEqual(self.asked, [])
        self.updated["SD-2"] = "2"
        server.read_jira(False)
        self.assertEqual(self.asked, ["SD-2"])
        server.read_jira(True)
        self.assertEqual(sorted(self.asked[1:]), ["SD-1", "SD-2"])

    def test_a_key_jira_does_not_know_stays_unknown(self):
        live = server.read_jira(True)
        self.assertEqual((live["SD-000"]["jira_ok"], live["SD-1"]["jira_status"]), (False, "UAT"))
        self.assertEqual(server.manual_check(live["SD-000"], [pr()])["state"], "unknown")

    def test_live_jira_replaces_the_snapshot(self):
        old = snap(jira_status="To Do", vision=vision("automation"), fetched_at="2020-01-01T00:00:00+00:00", error="boom")
        merged = server.with_live_jira({"SD-1": old, "SD-9": old}, server.read_jira(True))
        self.assertEqual([merged["SD-1"][f] for f in ("jira_status", "vision", "fetched_at", "error")], ["UAT", None, None, None])
        self.assertEqual(merged["SD-9"], old)


class TokenOwner(unittest.TestCase):
    def test_the_name_comes_from_the_newest_assigned_issue(self):
        found = {"issues": [{"fields": {"assignee": {"displayName": "Ada Dev"}}}]}
        with mock.patch.object(server, "jira_call", return_value=found) as call:
            self.assertEqual(server.token_owner(), "Ada Dev")
        self.assertIn("currentUser()", call.call_args.args[1]["jql"])
        with mock.patch.object(server, "jira_call", return_value={"issues": []}):
            self.assertEqual(server.token_owner(), "")


class JiraHttp(unittest.TestCase):
    def serve(self, status, headers=(), body=b"{}"):
        seen = []

        class Reply(server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, self.headers.get("Authorization")))
                self.send_response(status)
                for name, value in headers:
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        http = server.ThreadingHTTPServer(("127.0.0.1", 0), Reply)
        threading.Thread(target=http.serve_forever, daemon=True).start()
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        for name, value in (("JIRA_API", f"http://127.0.0.1:{http.server_port}"), ("JIRA_EMAIL", "a@b.test"), ("JIRA_TOKEN", "fake")):
            patch = mock.patch.object(server, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        return seen

    def test_the_token_is_sent_as_basic_auth(self):
        seen = self.serve(200, body=b'{"issues": []}')
        self.assertEqual(server.jira_call("/x"), {"issues": []})
        self.assertEqual(seen, [("/x", "Basic YUBiLnRlc3Q6ZmFrZQ==")])

    def test_a_redirect_is_not_followed_with_the_token(self):
        seen = self.serve(302, [("Location", "/elsewhere")])
        with self.assertRaisesRegex(RuntimeError, "302"):
            server.jira_call("/x")
        self.assertEqual([path for path, _ in seen], ["/x"])

    def test_errors_explain_themselves_without_the_token(self):
        self.serve(401)
        with self.assertRaises(RuntimeError) as caught:
            server.jira_call("/x")
        self.assertIn("read:jira-work", str(caught.exception))
        self.assertNotIn("fake", str(caught.exception))
        with mock.patch.object(server, "JIRA_API", "http://127.0.0.1:1"), self.assertRaisesRegex(RuntimeError, "Bağlantı"):
            server.jira_call("/x")


class Merge(unittest.TestCase):
    def test_states(self):
        self.assertEqual(server.merge_check(pr(mergeable="CONFLICTING", isDraft=True))["state"], "fail")
        self.assertEqual(server.merge_check(pr(isDraft=True))["state"], "wait")
        self.assertEqual(server.merge_check(pr(mergeable="UNKNOWN"))["state"], "unknown")
        self.assertEqual(server.merge_check(pr())["state"], "pass")


class Manual(unittest.TestCase):
    def check(self, s):
        c = server.manual_check(s, [pr()])
        return c["state"], c["label"]

    def test_missing_or_failed_reads_are_unknown(self):
        self.assertEqual(self.check(None)[0], "unknown")
        self.assertEqual(self.check({"error": "boom"})[0], "unknown")
        self.assertEqual(self.check(snap(jira_ok=False, manual_test={"result": "NONE", "at": None}))[0], "unknown")

    def test_results(self):
        self.assertEqual(self.check(snap()), ("pass", "Geçti"))
        self.assertEqual(self.check(snap(manual_test={"result": "NONE", "at": None})), ("fail", "Koşulmadı"))
        self.assertEqual(self.check(snap(manual_test={"result": "FAIL", "at": None})), ("fail", "Kaldı"))
        self.assertEqual(self.check(snap(manual_checks_pending=2)), ("wait", "2 case bekliyor"))
        self.assertEqual(self.check(snap(manual_test={"result": "NOT APPLICABLE", "at": None})), ("na", "Gerekmiyor"))
        self.assertEqual(self.check(snap(manual_test={"result": "NOT NEEDED", "at": None})), ("na", "Gerekmiyor"))
        self.assertEqual(self.check(snap(manual_test={"result": "OTHER", "at": None})), ("unknown", "Sonuç belirsiz"))
        counted = snap(manual_test={"result": "FAIL", "at": None}, manual_counts={"pass": 3, "fail": 1, "blocked": 0, "mocked": 0, "untested": 2})
        c = server.manual_check(counted, [pr()])
        self.assertEqual((c["sub"], c["state"]), ("3\u00a0pass, 1\u00a0fail, 2\u00a0untested", "fail"))
        self.assertIn("3 pass, 1 fail, 0 blocked, 0 mocked, 2 untested", c["detail"])
        self.assertEqual(server.manual_check(snap(), [pr()])["sub"], "")
        # 12:00+03:00 is 09:00Z, one hour before the commit.
        self.assertEqual(self.check(snap(manual_test={"result": "PASS", "at": "2026-11-19T12:00:00.000+0300"})),
                         ("wait", "Tekrar koş"))

    def test_a_report_without_a_failed_case_is_not_red(self):
        def state(result, **counts):
            return self.check(snap(manual_test={"result": result, "at": None}, manual_counts={"pass": 7, "fail": 0, **counts}))[0]
        self.assertEqual(state("BLOCKED", blocked=7), "wait")
        self.assertEqual(state("BLOCKED", fail=1), "fail")
        self.assertEqual(state("WORKFLOW-FAIL"), "wait")
        self.assertEqual(state("FAIL", fail=3), "fail")
        self.assertEqual(self.check(snap(manual_test={"result": "BLOCKED", "at": None}))[0], "wait")


class Automation(unittest.TestCase):
    def check(self, *commits, repo="api", s=None):
        c = server.automation_check(pr(history=history(*commits), repository={"nameWithOwner": "o/" + repo, "name": repo}), s)
        return c["state"], c["label"]

    PASSED = {"smoke": "SUCCESS", "auto": "SUCCESS"}

    def test_the_head_commit_statuses_decide(self):
        self.assertEqual(self.check(self.PASSED), ("pass", "Geçti"))
        self.assertEqual(self.check({"smoke": "SUCCESS", "auto": "FAILURE"}), ("fail", "Kaldı"))
        self.assertEqual(self.check({"smoke": "ERROR", "auto": "SUCCESS"}), ("fail", "Kaldı"))
        self.assertEqual(self.check({"smoke": "PENDING", "auto": "SUCCESS"}), ("wait", "Koşuyor"))

    def test_a_required_status_makes_automation_needed_outside_the_list(self):
        c = server.automation_check(pr(history=history({}), required=["qa/smoke"],
                                       repository={"nameWithOwner": "o/other", "name": "other"}), None)
        self.assertEqual((c["state"], c["label"]), ("fail", "Koşulacak"))
        self.assertEqual(self.check({}, repo="other"), ("na", "Gerekmiyor"))

    def test_a_branch_that_requires_only_smoke_does_not_wait_for_automation(self):
        smoke_only = lambda *commits: server.automation_check(pr(history=history(*commits), required=["qa/smoke"],
                                                                  repository={"nameWithOwner": "o/other", "name": "other"}), None)
        self.assertEqual(smoke_only({"smoke": "SUCCESS"})["state"], "pass")
        self.assertEqual(smoke_only({"smoke": "SUCCESS"}, {})["label"], "Tekrar koş")
        self.assertIn("smoke sonucu yok", smoke_only({})["detail"])

    def test_both_suites_are_needed(self):
        self.assertEqual(self.check({"auto": "SUCCESS"}), ("fail", "Smoke eksik"))
        self.assertEqual(self.check({"smoke": "SUCCESS"}), ("fail", "Otomasyon eksik"))
        self.assertEqual(self.check({"smoke": "SUCCESS"}, repo="contract-testing")[0], "wait")

    def test_a_new_commit_drops_an_earlier_pass(self):
        self.assertEqual(self.check(self.PASSED, {}), ("fail", "Tekrar koş"))
        self.assertEqual(self.check(self.PASSED, {}, repo="contract-testing"), ("wait", "Tekrar koş"))
        self.assertEqual(self.check({"smoke": "SUCCESS", "auto": "FAILURE"}, {}), ("fail", "Koşulacak"))

    def test_never_run(self):
        for repo in ("api", "web", "worker", "admin"):
            self.assertEqual(self.check({}, repo=repo), ("fail", "Koşulacak"))
        self.assertEqual(self.check({}, repo="contract-testing"), ("na", "Gerekmiyor"))

    def test_a_machine_raised_after_the_last_commit_is_waiting_for_its_result(self):
        raised = lambda epoch, kind="automation": snap(vision={**vision(kind), "created_at": epoch})
        after, before = "1795085100", "1795071600"  # 2026-11-19 10:45Z and 07:00Z; the commit is at 10:00Z
        self.assertEqual(self.check({}, s=raised(after)), ("wait", "Sonuç bekleniyor"))
        self.assertEqual(self.check({}, s=raised(before)), ("fail", "Koşulacak"))
        self.assertEqual(self.check({}, s=raised(after, "test")), ("fail", "Koşulacak"))
        self.assertEqual(self.check({}, repo="contract-testing", s=raised(after)), ("na", "Gerekmiyor"))

    def test_a_run_jira_says_started_is_running_until_it_is_too_old(self):
        ago = lambda **kw: (datetime.now(timezone.utc) - timedelta(**kw)).isoformat()
        self.assertEqual(self.check({}, s=snap(automation_started=ago(minutes=5))), ("wait", "Koşuyor"))
        self.assertEqual(self.check({}, s=snap(automation_started=ago(hours=9))), ("fail", "Koşulacak"))
        self.assertEqual(self.check({}, s=snap(automation_started="2026-11-19T09:00:00+00:00")), ("fail", "Koşulacak"))
        self.assertEqual(self.check({}, repo="contract-testing", s=snap(automation_started=ago(minutes=5))), ("na", "Gerekmiyor"))
        self.assertEqual(self.check(self.PASSED, s=snap(automation_started=ago(minutes=5))), ("pass", "Geçti"))

    def test_ci_leaves_the_automation_statuses_to_their_own_column(self):
        status = lambda name, state: {"__typename": "StatusContext", "context": name, "state": state, "createdAt": "2026-11-19T10:00:00Z"}
        c = server.ci_check(pr(commits=checks(run("unit", "SUCCESS"), status("qa/smoke", "FAILURE"), status("Automation Result", "PENDING"))))
        self.assertEqual(c["state"], "pass")


class Answers(unittest.TestCase):
    def test_a_page_closed_before_its_answer_is_not_an_error(self):
        handler = server.Handler.__new__(server.Handler)
        handler.request_version, handler.requestline = "HTTP/1.1", "GET /api/tasks HTTP/1.1"
        for gone in (BrokenPipeError, ConnectionResetError):
            handler.wfile = mock.Mock(write=mock.Mock(side_effect=gone))
            handler._send(200, {})


class Tasks(unittest.TestCase):
    def test_rejected_is_hidden_and_the_jira_title_wins(self):
        prs = [pr(), pr(number=2, title="SD-2 | Other", headRefName="feature/SD-2")]
        tasks, hidden = server.build_tasks(prs, {"SD-1": snap(jira_status="Rejected"),
                                                 "SD-2": snap(key="SD-2", issue_title="Jira title")}, ME)
        self.assertEqual(([(t["key"], t["title"]) for t in tasks], hidden), ([("SD-2", "Jira title")], 1))
        tasks, hidden = server.build_tasks(prs[:1], {"SD-1": snap(jira_status="To Do")}, ME)
        self.assertEqual(([t["jira_status"] for t in tasks], hidden), (["To Do"], 0))

    def test_a_column_shows_the_worst_pr(self):
        tasks, _ = server.build_tasks([pr(), pr(number=2, mergeable="CONFLICTING")], {}, ME)
        merge = tasks[0]["columns"][3]
        self.assertEqual((merge["state"], merge["sub"], tasks[0]["group"]), ("fail", "1/2 PR", "problem"))

    def test_a_task_is_ready_only_when_everything_passes(self):
        good = pr(reviewDecision="APPROVED", commits=checks(run("unit", "SUCCESS")),
                  history=history({"smoke": "SUCCESS", "auto": "SUCCESS"}),
                  latestOpinionatedReviews={"nodes": [review(ALI, "APPROVED", "2026-11-19T10:00:00Z")]})
        group = lambda s: server.build_tasks([good], {"SD-1": s}, ME)[0][0]["group"]
        self.assertEqual(group(snap()), "ready")
        self.assertEqual([c["id"] for c in server.build_tasks([good], {}, ME)[0][0]["columns"]], [c for c, _ in server.COLUMNS])
        self.assertEqual(group(snap(jira_gate="blocked")), "problem")
        self.assertEqual(server.build_tasks([{**good, "history": history({})}], {"SD-1": snap()}, ME)[0][0]["group"], "problem")
        self.assertEqual(server.build_tasks([good], {}, ME)[0][0]["group"], "waiting")

    def test_a_task_github_lets_merge_is_ready_once_the_tests_passed(self):
        good = pr(reviewDecision="APPROVED", mergeStateStatus="UNSTABLE", commits=checks(run("lint", "FAILURE")),
                  history=history({"smoke": "SUCCESS", "auto": "SUCCESS"}),
                  latestOpinionatedReviews={"nodes": [review(ALI, "APPROVED", "2026-11-19T10:00:00Z")]})
        tested_before_last_commit = snap(manual_test={"result": "PASS", "at": "2026-11-19T11:00:00.000+0300"})
        group = lambda p, s=tested_before_last_commit: server.build_tasks([p], {"SD-1": s}, ME)[0][0]["group"]
        self.assertEqual(group(good), "ready")
        self.assertEqual(group({**good, "mergeStateStatus": "BLOCKED"}), "problem")
        self.assertEqual(group({**good, "isDraft": True}), "problem")
        self.assertEqual(group({**good, "reviewDecision": "CHANGES_REQUESTED"}), "problem")
        self.assertEqual(group({**good, "history": history({})}), "problem")
        self.assertEqual(group(good, snap(manual_test={"result": "FAIL", "at": "2026-11-19T11:00:00.000+0300"})), "problem")
        self.assertEqual(group(good, snap(manual_test={"result": "NONE", "at": None})), "problem")
        self.assertEqual(group(good, snap(jira_gate="blocked")), "problem")

    def test_old_jira_data_is_marked(self):
        old = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
        manual = server.build_tasks([pr()], {"SD-1": snap(fetched_at=old)}, ME)[0][0]["columns"][4]
        self.assertIn("verisi", manual["sub"])


class Failure(unittest.TestCase):
    def test_the_real_reason_is_shown(self):
        self.assertEqual(server.failure_text('{"result": "Rate limited"}', ""), "Rate limited")
        self.assertEqual(server.failure_text('{"errors": []}', "gh: not found"), "gh: not found")
        self.assertIn("claude auth login", server.failure_text(
            '{"result": "Failed to authenticate: OAuth session expired and could not be refreshed"}', ""))


class Validate(unittest.TestCase):
    def test_rejects_wrong_key_and_bad_result(self):
        with self.assertRaises(ValueError):
            server.validate_entry(snap(key="SD-2"), "SD-1")
        with self.assertRaises(ValueError):
            server.validate_entry(snap(manual_test={"result": "MAYBE", "at": None}), "SD-1")
        self.assertEqual(server.validate_entry(snap(), "SD-1")["key"], "SD-1")


if __name__ == "__main__":
    unittest.main()
