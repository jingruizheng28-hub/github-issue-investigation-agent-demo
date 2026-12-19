"""Public GitHub input validation and issue retrieval."""

import re

import httpx

from shared import IssueInfo


_REPO = (
    r"https://github\.com/"
    r"([a-z0-9](?:-?[a-z0-9])*)/"
    r"([a-z0-9_.-]{1,100})"
)


def parse_repo_url(url: str) -> str:
    match = re.fullmatch(_REPO + "/?", url, re.I | re.ASCII)
    if not match or len(match[1]) > 39 or match[2] in (".", ".."):
        raise ValueError("Invalid GitHub repository URL")
    return f"{match[1]}/{match[2]}"


def parse_issue_url(url: str) -> tuple[str, int]:
    match = re.fullmatch(r"(.+[^/])/issues/([0-9]+)/?", url)
    if not match or int(match[2]) == 0:
        raise ValueError("Invalid GitHub issue URL")
    return parse_repo_url(match[1]), int(match[2])


def validate_version(version: str | None) -> None:
    if version is not None and not re.fullmatch(r"[a-fA-F0-9]{40}", version):
        raise ValueError("Expected a full 40-character commit SHA")


def validate_inputs(repo_url: str, issue_url: str, version: str | None) -> None:
    if parse_repo_url(repo_url).lower() != parse_issue_url(issue_url)[0].lower():
        raise ValueError("Issue belongs to a different repository")
    validate_version(version)


class GitHubIssueError(Exception):
    def __init__(self, message: str, response: httpx.Response | None = None):
        super().__init__(message)
        self.status_code = response.status_code if response is not None else None
        headers = response.headers if response is not None else {}
        self.retry_after = headers.get("retry-after")
        self.rate_limit_reset = headers.get("x-ratelimit-reset")


def _check_response(response: httpx.Response) -> None:
    code = response.status_code
    if code == 200:
        return
    if code == 404:
        message = "Repository or issue not found"
    elif code == 429 or (code == 403 and (
        "retry-after" in response.headers
        or response.headers.get("x-ratelimit-remaining") == "0"
        or "rate limit" in response.text.lower()
    )):
        message = "GitHub rate limit exceeded"
    elif code in (401, 403):
        message = "GitHub authentication or permission denied"
    elif code >= 500:
        message = "GitHub server error"
    else:
        message = "Unexpected GitHub HTTP status"
    raise GitHubIssueError(message, response)


class GitHubIssueClient:
    """An injected public HTTP client remains owned by its caller."""

    def __init__(self, client: httpx.Client | None = None):
        self.client = client

    def fetch_issue(self, issue_url: str, *, timeout: float = 10.0) -> IssueInfo:
        repo, number = parse_issue_url(issue_url)
        get = self.client.get if self.client is not None else httpx.get
        try:
            response = get(
                f"https://api.github.com/repos/{repo}/issues/{number}",
                headers={"Accept": "application/vnd.github+json"},
                timeout=timeout,
                follow_redirects=False,
                auth=None,
            )
        except httpx.TimeoutException as exc:
            raise GitHubIssueError("GitHub request timed out") from exc
        except httpx.RequestError as exc:
            raise GitHubIssueError("GitHub network error") from exc

        _check_response(response)
        try:
            data = response.json()
        except ValueError as exc:
            raise GitHubIssueError("Invalid GitHub JSON", response) from exc
        if not isinstance(data, dict) or "pull_request" in data:
            raise GitHubIssueError("Expected a GitHub issue", response)
        title, body, url = data.get("title"), data.get("body"), data.get("html_url")
        if (
            type(data.get("number")) is not int or data["number"] != number
            or not isinstance(title, str) or not isinstance(url, str)
            or (body is not None and not isinstance(body, str))
        ):
            raise GitHubIssueError("Invalid GitHub issue schema", response)
        try:
            full_name, returned_number = parse_issue_url(url)
        except ValueError as exc:
            raise GitHubIssueError("Invalid GitHub issue URL", response) from exc
        if full_name.lower() != repo.lower() or returned_number != number:
            raise GitHubIssueError("Unexpected GitHub issue identity", response)
        return IssueInfo(full_name, number, title, body or "", url)
