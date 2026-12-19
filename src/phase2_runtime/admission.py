"""Narrow, operator-owned admission for a *single controlled* public task.

There is no general external repository mode, model fallback, or code-loading
plugin option. Input is never read from the issue or investigated checkout.
"""

from __future__ import annotations

from dataclasses import dataclass
from base64 import urlsafe_b64encode
from importlib import metadata
from importlib.util import find_spec
from pathlib import Path
import re
import sys

from . import A_SHA, B_SHA, SDK_VERSION
from .safety import (Blocked, decode, encode, image_id, object_id, plain, public,
                     read, require, safe_path, sha)


ROOT = Path(__file__).resolve().parents[1]
BASELINE = "2e7ccf9a09408d1b95c0c52be1d9a3f6c057af16c516999e06dc56d3dca05a5b"
MODULES = ("agent", "shared", "environment", "sandbox_images", "phase2_runtime")
PROVIDER = "cortensor_portal"
_DEPS = {"openminion": "openminion.modules.llm.runtime.client",
         "httpx": "httpx", "jsonschema": "jsonschema"}


@dataclass(frozen=True)
class Target:
    repo_url: str
    issue_url: str
    requested_version: str | None = None
    allow_tests: bool = False

    def identity(self):
        from agent.github import parse_issue_url, parse_repo_url, validate_inputs

        try:
            validate_inputs(self.repo_url, self.issue_url, self.requested_version)
            repo = parse_repo_url(self.repo_url)
            _, number = parse_issue_url(self.issue_url)
        except (ValueError, TypeError):
            raise Blocked("invalid_github_target") from None
        require(type(self.allow_tests) is bool and number < 2**63, "invalid_task_options")
        public(repo)
        return repo.lower(), number


@dataclass(frozen=True)
class Control:
    repository: str
    issue_number: int
    commit_id: str
    issue_sha256: str
    model: str
    images: tuple[str, ...]
    tests_permitted: bool
    pr6: str
    pr7: str
    provider: str = PROVIDER

    def scope(self):
        # These three permissions are mandatory preconditions in authorization().
        return dict(scope="controlled_public_fixture", provider=self.provider, repository=self.repository,
                    issue_number=self.issue_number, issue_sha256=self.issue_sha256,
                    commit_id=self.commit_id, tests_permitted=self.tests_permitted, model=self.model,
                    images=list(self.images), pr6=self.pr6, pr7=self.pr7,
                    environment_permitted=True, transfer_permitted=True, charges_permitted=True)

    def check(self, target: Target):
        require(target.identity() == (self.repository, self.issue_number), "target_not_approved")
        require(target.requested_version is None
                or target.requested_version.lower() == self.commit_id, "commit_not_approved")
        require(not target.allow_tests or self.tests_permitted is True, "tests_not_approved")

    def check_issue(self, issue):
        from agent.github import parse_issue_url

        name, number = parse_issue_url(issue.html_url)
        require(name.lower() == self.repository == issue.repository_full_name.lower()
                and type(issue.issue_number) is int and number == self.issue_number == issue.issue_number,
                "issue_identity_mismatch")
        # A changed issue must not silently change the approved transfer.
        require(sha(encode([issue.title, issue.body])) == self.issue_sha256, "issue_changed")
        public([issue.title, issue.body])


def authorization(path: Path) -> Control:
    """Permission comes from the trusted operator. This file is not proof of consent."""
    require(path.name.endswith(".json") and not path.name.startswith(".") and safe_path(path.name),
            "control_file_required")
    return parse_scope(decode(read(path, 16_384)))


def parse_scope(obj) -> Control:
    fields = {"scope", "repository", "issue_number", "commit_id", "issue_sha256",
              "model", "provider", "images", "tests_permitted", "pr6", "pr7",
              "environment_permitted", "transfer_permitted", "charges_permitted"}
    require(type(obj) is dict and set(obj) == fields, "invalid_control")
    require(obj["scope"] == "controlled_public_fixture" and obj["provider"] in (PROVIDER, "deepseek")
            and (obj["provider"] == "deepseek") == (obj["model"] == "deepseek-flash"),
            "external_investigation_closed")
    for name in ("environment_permitted", "transfer_permitted", "charges_permitted"):
        require(obj[name] is True, "missing_" + name)
    require(type(obj["tests_permitted"]) is bool and type(obj["issue_number"]) is int
            and 0 < obj["issue_number"] < 2**63 and type(obj["repository"]) is str
            and object_id(obj["commit_id"], 40) and type(obj["model"]) is str
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", obj["model"])
            and all(object_id(obj[k], 64) for k in ("issue_sha256", "pr6", "pr7"))
            and type(obj["images"]) is list and 1 <= len(obj["images"]) <= 3
            and all(map(image_id, obj["images"]))
            and len(set(obj["images"])) == len(obj["images"]), "invalid_control")
    repo = "https://github.com/" + obj["repository"]
    name, _ = Target(repo, repo + "/issues/1").identity()
    require(name == obj["repository"].lower(), "invalid_control")
    public(obj)
    return Control(obj["repository"].lower(), obj["issue_number"], obj["commit_id"],
                   obj["issue_sha256"], obj["model"], tuple(obj["images"]),
                   obj["tests_permitted"], obj["pr6"], obj["pr7"], obj["provider"])


def versions():
    def installed(package):
        try:
            return metadata.version(package)
        except metadata.PackageNotFoundError:
            return None

    return dict(a_sha=A_SHA, b_sha=B_SHA, sdk=installed("openminion"),
                python=".".join(map(str, sys.version_info[:3])),
                httpx=installed("httpx"), jsonschema=installed("jsonschema"),
                provider=PROVIDER, pr6=None, pr7=None, model=None, image_id=None)


def dependency_files(*, loaded=False):
    """Check selected entry points against installed wheel RECORD, without importing the SDK."""
    fingerprints = {}
    for package, module in _DEPS.items():
        dist = metadata.distribution(package)
        relative = module.replace(".", "/") + (".py" if "." in module else "/__init__.py")
        matches = [p for p in dist.files or () if p.as_posix() == relative]
        require(len(matches) == 1 and matches[0].hash and matches[0].hash.mode == "sha256",
                "dependency_manifest")
        expected = dist.locate_file(relative)
        digest = sha(read(expected, 8_000_000))
        require(urlsafe_b64encode(bytes.fromhex(digest)).decode().rstrip("=") == matches[0].hash.value,
                "dependency_changed")
        spec = find_spec(package)
        require(spec and spec.origin and Path(spec.origin).absolute()
                == dist.locate_file(package + "/__init__.py").absolute(), "dependency_shadowed")
        if loaded:
            actual = getattr(sys.modules.get(module), "__file__", None)
            require(actual and Path(actual).absolute() == expected.absolute(), "wrong_dependency_import")
        fingerprints[package] = digest
    return fingerprints


def _manifest(path, owner):
    require(path.name == "files.sha256", "manifest_name")
    raw = read(path)
    names = {}
    for line in raw.decode("utf-8-sig").splitlines():
        match = re.fullmatch(r"([0-9a-fA-F]{64}) [ *](.+)", line)
        require(match, "invalid_manifest")
        name = match[2].replace("\\", "/")
        require(all(p and p not in (".", "..") and ":" not in p for p in name.split("/"))
                and name.casefold() not in names, "invalid_manifest_path")
        names[name.casefold()] = (name, match[1].lower())
    relevant = {}
    for name, digest in names.values():
        if name.split("/")[0].casefold() in MODULES or name.casefold().startswith("config/"):
            allowed = ("environment/", "sandbox_images/") if owner == "pr6" else ("phase2_runtime/",)
            require(name.startswith(allowed) and safe_path(name), "overlay_outside_scope")
            relevant[name] = digest
    require(relevant, "missing_" + owner + "_sources")
    return sha(raw), relevant


def check_sources(baseline: Path, pr6: Path, pr7: Path, control: Control | None = None):
    """Check the actual product tree, including new PR6 packages, before importing them."""
    require(baseline.name == "INITIAL-COMBINED.json", "baseline_name")
    raw = read(baseline)
    require(sha(raw) == BASELINE, "baseline_changed")
    base = decode(raw)
    require(base["A11"] == A_SHA and base["B14"] == B_SHA and len(base["files"]) == 159,
            "wrong_base_version")
    expected = {p: h for p, h in base["files"].items()
                if p.split("/")[0] in MODULES or p == "config/defaults.toml"}
    v = versions()
    for name, path in (("pr6", pr6), ("pr7", pr7)):
        identifier, delta = _manifest(path, name)
        if control:
            require(identifier == getattr(control, name), name + "_not_approved")
        expected.update(delta)
        v[name] = identifier
    require("environment/exploration.py" in expected or
            "environment/exploration/__init__.py" in expected, "pr6_missing")
    for name, digest in expected.items():
        require(sha(read(ROOT / name, 8_000_000)) == digest, "source_mismatch")
    for package in MODULES:
        for path in (ROOT / package).rglob("*"):
            if path.suffix.lower() in {".py", ".so", ".pyd", ".pyw"} or (
                    path.suffix.lower() == ".pyc" and path.parent.name != "__pycache__"):
                require(path.relative_to(ROOT).as_posix() in expected, "untracked_module")
    v["source_sha256"] = sha(encode(expected))
    check_origins()
    return v


def check_origins():
    for name, module in tuple(sys.modules.items()):
        if module and name.split(".")[0] in MODULES:
            path = Path(getattr(module, "__file__", "") or "")
            local = ROOT.joinpath(*name.split("."))
            require(path.absolute() in (local.with_suffix(".py"), local / "__init__.py"),
                    "unexpected_import_origin")


def preflight(baseline=None, pr6=None, pr7=None, control=None):
    """No SDK, repository, model configuration, Docker, network or credential access."""
    v, gaps = versions(), []
    if v["sdk"] != SDK_VERSION:
        gaps.append("sdk_version")
    if not v["httpx"] or not v["jsonschema"]:
        gaps.append("dependencies_missing")
    if sys.version_info[:2] != (3, 12):
        gaps.append("python_3_12_required")
    if not any((ROOT / p).is_file() for p in (
            "environment/exploration.py", "environment/exploration/__init__.py")):
        gaps.append("pr6_missing")
    for path, name in ((baseline, "baseline"), (pr6, "pr6_manifest"), (pr7, "pr7_manifest")):
        if not path:
            gaps.append(name + "_required")
    if baseline and pr6 and pr7:
        try:
            v = check_sources(baseline, pr6, pr7, control)
        except Blocked as exc:
            gaps.append(str(exc))
        except (OSError, ValueError, UnicodeError):
            gaps.append("source_verification_failed")
    if not gaps:
        try:
            v["dependency_sha256"] = dependency_files()
        except Blocked as exc:
            gaps.append(str(exc))
        except (ImportError, OSError, ValueError):
            gaps.append("dependency_check_failed")
    if not gaps and control is not None:
        v["provider"] = control.provider
    return {"versions": v, "gaps": list(dict.fromkeys(gaps)), "step_4b_external": "closed",
            "status": "blocked" if gaps else "local_sources_checked"}


def controlled_directories(output: Path, data: Path, control: Path):
    output, data = plain(output, directory=True), plain(data, directory=True)
    for path in (output, data):
        require(path != path.parent and not path.is_relative_to(ROOT)
                and not ROOT.is_relative_to(path), "separate_storage_required")
    require(not output.is_relative_to(data) and not data.is_relative_to(output)
            and not control.absolute().is_relative_to(data)
            and not control.absolute().is_relative_to(output), "separate_storage_required")
    # WorkspaceManager runs startup recovery in its constructor. Never point
    # it at an unrelated, busy or previously interrupted task's data.
    require(not any(data.iterdir()), "dedicated_empty_data_required")
    return output, data
