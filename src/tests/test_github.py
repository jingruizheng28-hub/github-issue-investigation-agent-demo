import unittest

import httpx

from agent import GitHubIssueClient, GitHubIssueError
from agent.github import parse_issue_url, parse_repo_url, validate_inputs, validate_version
from tests.fakes import ISSUE, REPO, SHA


class GitHubTests(unittest.TestCase):
    def setUp(self):
        self.data = dict(number=7, title="Empty input", body="Parser fails", html_url=ISSUE)

    def fetch(self, response):
        def handler(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(str(request.url), "https://api.github.com/repos/example/parser/issues/7")
            self.assertEqual(request.headers["accept"], "application/vnd.github+json")
            self.assertEqual(request.extensions["timeout"]["read"], 2.5)
            if isinstance(response, Exception):
                raise response
            return response

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            return GitHubIssueClient(client).fetch_issue(ISSUE, timeout=2.5)

    def test_urls(self):
        self.assertEqual(parse_repo_url(REPO + "/"), "example/parser")
        for url in (ISSUE, ISSUE + "/"):
            with self.subTest(url=url):
                self.assertEqual(parse_issue_url(url), ("example/parser", 7))
                validate_inputs(REPO.upper(), url, None)
        with self.assertRaises(ValueError):
            validate_inputs(REPO + "2", ISSUE, None)

    def test_repeated_issue_slashes(self):
        for path in ("//issues/7", "///issues/7", "/issues//7", "/issues/7//"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                parse_issue_url(REPO + path)

    def test_invalid_urls(self):
        for url in (
            REPO.replace("https", "http"), REPO.replace("github.com", "github.com.evil"),
            REPO.replace("github", "user:pass@github"), REPO.replace(".com", ".com:8080"),
            REPO + "?", REPO + "#x", REPO + "/..", REPO.replace("example", "-bad"),
            REPO.replace("parser", ".."), REPO + "%2F",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                parse_repo_url(url)
        for suffix in ("pull/7", "issues/0", "issues/-1", "issues/x", "issues/1.2",
                       "issues/7?", "issues/7#"):
            with self.subTest(suffix=suffix), self.assertRaises(ValueError):
                parse_issue_url(REPO + "/" + suffix)

    def test_versions(self):
        validate_version(None)
        validate_version(SHA.upper())
        for value in ("", "main", "v1.0", SHA[:-1], SHA + "1", "g" * 40):
            with self.assertRaises(ValueError):
                validate_version(value)

    def test_metadata(self):
        issue = self.fetch(httpx.Response(200, json=self.data))
        self.assertEqual(issue.repository_full_name, "example/parser")
        self.assertEqual(issue.issue_number, 7)
        self.assertEqual(issue.title, "Empty input")
        self.assertEqual(issue.body, "Parser fails")
        self.assertEqual(issue.html_url, ISSUE)
        self.data["body"] = None
        self.assertEqual(self.fetch(httpx.Response(200, json=self.data)).body, "")
        del self.data["body"]
        self.assertEqual(self.fetch(httpx.Response(200, json=self.data)).body, "")

    def test_http_errors(self):
        for code, message in [(404, "not found"), (401, "permission"), (403, "permission"),
                              (500, "server"), (429, "rate limit")]:
            with self.assertRaisesRegex(GitHubIssueError, message) as error:
                self.fetch(httpx.Response(code))
            self.assertEqual(error.exception.status_code, code)

    def test_rate_limit(self):
        headers = {"Retry-After": "30", "X-RateLimit-Reset": "1800000000"}
        with self.assertRaisesRegex(GitHubIssueError, "rate limit") as error:
            self.fetch(httpx.Response(403, headers=headers))
        self.assertEqual(error.exception.retry_after, "30")
        self.assertEqual(error.exception.rate_limit_reset, "1800000000")

    def test_transport_errors(self):
        with self.assertRaisesRegex(GitHubIssueError, "timed out"):
            self.fetch(httpx.ReadTimeout("timeout"))
        with self.assertRaisesRegex(GitHubIssueError, "network"):
            self.fetch(httpx.ConnectError("offline"))

    def test_invalid_responses(self):
        with self.assertRaisesRegex(GitHubIssueError, "JSON"):
            self.fetch(httpx.Response(200, content=b"{"))
        for data in ([], {}, self.data | {"number": 8}, self.data | {"body": 42},
                     self.data | {"pull_request": {}}, self.data | {"html_url": ISSUE + "1"}):
            with self.assertRaises(GitHubIssueError):
                self.fetch(httpx.Response(200, json=data))
