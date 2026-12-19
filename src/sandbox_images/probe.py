"""Run offline, without a workspace, before admitting an image."""
import hashlib
import importlib
import importlib.metadata
import json
import platform
import signal
import sys
from pathlib import Path

signal.alarm(25)  # Bound a stuck import even if the health-check client disconnects.
root = Path(__file__).parent
role = sys.argv[1]
imports = {
    "general": ["httpx", "requests", "yaml"],
    "data": ["numpy", "pandas", "scipy"],
    "web": ["flask", "fastapi", "pydantic"],
}
versions = {}
errors = []
for layer in dict.fromkeys(("general", role)):
    for line in (root / f"{layer}.lock").read_text().splitlines():
        package = line.split("==")[0]
        try:
            versions[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            errors.append(package)
    for name in imports[layer]:
        try:
            importlib.import_module(name)
        except Exception:
            errors.append(name)

package = root / "_issue_agent_runtime"
sys.path.insert(0, str(root))
from _issue_agent_runtime.adapters import template_class
from _issue_agent_runtime.rules import CASES

for template in CASES:
    template_class(template)

# Report paths relative to the same source tree as the host. Anything
# outside the package besides this probe is an unexpected image script.
scripts = {}
for path in root.rglob("*.py"):
    if path == Path(__file__):
        key = "probe.py"
    else:
        key = path.relative_to(package).as_posix()
    if key in scripts:
        raise ValueError("duplicate runtime script")
    scripts[key] = hashlib.sha256(path.read_bytes()).hexdigest()

print(json.dumps({
    "package": package.name,
    "python": platform.python_version(),
    "versions": versions,
    "import_errors": errors,
    "scripts": scripts,
}))
