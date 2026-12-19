"""In-memory fixtures only. No host file reads."""

from agent.exploration import RepositoryPage, Source


class FakeRepositoryExplorationPort:
    def __init__(self):
        self.calls = []
        self.files = {"src/parser.py": "def parse():\n    return None", "README.md": "parse"}
        self.error = None

    def page(self, task_id, commit_id, operation, args, timeout, items, limit):
        self.calls.append((task_id, commit_id, operation, args, timeout))
        if self.error:
            raise self.error
        return RepositoryPage(task_id, commit_id, tuple(items[:limit]), len(items) > limit)

    async def list_repository_files(self, task_id, commit_id, *, path, limit, timeout_seconds):
        items = [Source(p) for p in self.files if path is None or p.startswith(path + "/")]
        return self.page(task_id, commit_id, "list", path, timeout_seconds, items, limit)

    async def search_code(self, task_id, commit_id, *, query, limit, timeout_seconds):
        items = [Source(p, i, i, line) for p, text in self.files.items()
                 for i, line in enumerate(text.splitlines(), 1) if query in line]
        return self.page(task_id, commit_id, "search", query, timeout_seconds, items, limit)

    async def read_file(self, task_id, commit_id, *, path, start_line, end_line, timeout_seconds):
        lines = self.files[path].splitlines()[start_line - 1:end_line]
        items = [Source(path, start_line, start_line + len(lines) - 1, "\n".join(lines))] if lines else []
        return self.page(task_id, commit_id, "read", path, timeout_seconds, items, 1)
