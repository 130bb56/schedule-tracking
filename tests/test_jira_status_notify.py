import unittest
from io import StringIO
from contextlib import redirect_stdout
from datetime import date
from unittest.mock import patch

import jira_status_notify as notify


FIELD = "customfield_10015"
TODAY = date(2026, 12, 26)
BASE = "https://example.atlassian.net"
IN_PROGRESS = {"name": "In Progress", "statusCategory": {"key": "indeterminate"}}


def issue(key="WORK-1", start="2026-12-26", status="To Do", kind="Task"):
    return {"key": key, "fields": {
        "status": {"name": status, "statusCategory": {"key": "new"}},
        "issuetype": {"name": kind},
        FIELD: start,
    }}


def transition():
    return {"id": "42", "name": "Start working", "to": IN_PROGRESS, "isAvailable": True}


class StartTaskTests(unittest.TestCase):
    def advance(self, issues, dry_run=False, field=FIELD):
        return notify.advance_started_tasks(BASE, "email", "token", issues, field, TODAY, dry_run)

    def test_date_boundary_and_status(self):
        for start, status, kind, expected in (
            ("2026-12-25", "To Do", "Task", True),
            ("2026-12-26", "To Do", "Task", True),
            ("2026-12-27", "To Do", "Task", False),
            (None, "To Do", "Task", False),
            ("invalid", "To Do", "Task", False),
            ("2026-12-26", "In Progress", "Task", False),
            ("2026-12-26", "Done", "Task", False),
            ("2026-12-26", "To Do", "Story", False),
        ):
            with self.subTest(start=start, status=status, kind=kind):
                self.assertEqual(notify.should_start_task(issue(start=start, status=status, kind=kind), FIELD, TODAY), expected)

    @patch("jira_status_notify.request_json")
    def test_transitions_today_and_past_only(self, request):
        today = issue("WORK-1")
        past = issue("WORK-2", "2026-12-25")
        future = issue("WORK-3", "2026-12-27")
        request.side_effect = [
            today, {"transitions": [{"id": "7", "to": {"name": "Done"}}, transition()]}, {},
            past, {"transitions": [transition()]}, {},
        ]
        self.assertEqual(self.advance([today, past, future]), [])
        posts = [c for c in request.call_args_list if c.args[1] == "POST"]
        self.assertEqual([c.args[0] for c in posts], [
            BASE + "/rest/api/3/issue/WORK-1/transitions",
            BASE + "/rest/api/3/issue/WORK-2/transitions",
        ])
        self.assertTrue(all(c.args[3] == {"transition": {"id": "42"}} for c in posts))
        self.assertEqual(notify.issue_status(today), "In Progress")
        self.assertEqual(notify.section_name(today, TODAY), "In Progress")
        self.assertEqual(notify.issue_status(future), "To Do")

    @patch("jira_status_notify.request_json")
    def test_dry_run_and_missing_field_do_not_write(self, request):
        task = issue()
        self.assertEqual(self.advance([task], dry_run=True), [])
        self.assertEqual(self.advance([task], field=None), [])
        request.assert_not_called()
        self.assertEqual(notify.issue_status(task), "To Do")

    @patch("jira_status_notify.request_json")
    def test_recheck_skips_task_changed_after_search(self, request):
        task = issue()
        request.return_value = issue(status="In Progress")
        self.assertEqual(self.advance([task]), [])
        request.assert_called_once()
        self.assertEqual(notify.issue_status(task), "In Progress")

    @patch("jira_status_notify.request_json")
    def test_failure_does_not_stop_other_tasks_or_fake_success(self, request):
        fail, ok = issue("WORK-1"), issue("WORK-2")
        request.side_effect = [
            fail, {"transitions": []},
            ok, {"transitions": [transition()]}, {},
        ]
        self.assertEqual(self.advance([fail, ok]), ["WORK-1"])
        self.assertEqual(notify.issue_status(fail), "To Do")
        self.assertEqual(notify.issue_status(ok), "In Progress")

    @patch("jira_status_notify.request_json")
    def test_post_failure_keeps_todo(self, request):
        task = issue()
        request.side_effect = [task, {"transitions": [transition()]}, RuntimeError("HTTP 403")]
        self.assertEqual(self.advance([task]), ["WORK-1"])
        self.assertEqual(notify.issue_status(task), "To Do")


class MainTests(unittest.TestCase):
    def test_main_updates_before_discord_report(self):
        task = issue(start="2020-01-01")
        env = {
            "JIRA_BASE_URL": BASE, "JIRA_EMAIL": "email",
            "JIRA_API_TOKEN": "token", "DISCORD_WEBHOOK_URL": "https://example.invalid",
            "DRY_RUN": "false",
        }
        def report(webhook, base, issues, field):
            self.assertEqual(notify.issue_status(issues[0]), "In Progress")
        with patch.dict("os.environ", env, clear=True), \
                patch.object(notify, "resolve_start_date_field", return_value=FIELD), \
                patch.object(notify, "fetch_jira_issues", return_value=[task]), \
                patch.object(notify, "request_json", side_effect=[task, {"transitions": [transition()]}, {}]), \
                patch.object(notify, "send_report", side_effect=report) as send:
            self.assertEqual(notify.main(), 0)
            send.assert_called_once()

    def test_main_dry_run_never_transitions_or_sends(self):
        env = {
            "JIRA_BASE_URL": BASE, "JIRA_EMAIL": "email",
            "JIRA_API_TOKEN": "token", "DISCORD_WEBHOOK_URL": "https://example.invalid",
            "DRY_RUN": "true",
        }
        with patch.dict("os.environ", env, clear=True), \
                patch.object(notify, "resolve_start_date_field", return_value=FIELD), \
                patch.object(notify, "fetch_jira_issues", return_value=[issue(start="2020-01-01")]), \
                patch.object(notify, "request_json") as request, \
                patch.object(notify, "send_report") as send:
            self.assertEqual(notify.main(), 0)
            request.assert_not_called()
            send.assert_not_called()


    def test_public_ci_dry_run_does_not_log_private_issues(self):
        env = {
            "JIRA_BASE_URL": BASE, "JIRA_EMAIL": "email", "JIRA_API_TOKEN": "token",
            "DISCORD_WEBHOOK_URL": "https://example.invalid", "DRY_RUN": "true",
            "GITHUB_ACTIONS": "true",
        }
        task = issue(start="2020-01-01")
        task["fields"]["summary"] = "Private task summary"
        output = StringIO()
        with patch.dict("os.environ", env, clear=True), \
                patch.object(notify, "resolve_start_date_field", return_value=FIELD), \
                patch.object(notify, "fetch_jira_issues", return_value=[task]), \
                patch.object(notify, "request_json") as request, \
                patch.object(notify, "send_report") as send, redirect_stdout(output):
            self.assertEqual(notify.main(), 0)
            request.assert_not_called()
            send.assert_not_called()
        self.assertNotIn("WORK-1", output.getvalue())
        self.assertNotIn("Private task summary", output.getvalue())
        self.assertNotIn(BASE, output.getvalue())
        self.assertIn("Would transition task", output.getvalue())


if __name__ == "__main__":
    unittest.main()
