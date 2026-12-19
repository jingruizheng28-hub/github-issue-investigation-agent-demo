"""Check fixed local images once at startup, independently and without a repository."""
import hashlib
import time
from dataclasses import dataclass, field
from pathlib import Path

from .model import IMAGE_ID, Deadline, Fault
from .docker import ROLE, DockerEngine

_BUILD = Path(__file__).resolve().parents[2] / "sandbox_images"
ROLES = ("general", "data", "web")


@dataclass(frozen=True)
class Image:
    role: str
    image_id: str | None = None
    python: str | None = None
    versions: dict = field(default_factory=dict)
    import_errors: list = field(default_factory=list)
    error_code: str | None = None

    @property
    def available(self):
        return self.image_id is not None and self.error_code is None


def _check(engine, role, deadline):
    tag = f"issue-agent-bpr4/{role}:py312-v7"
    image = engine.image(tag, deadline)
    image_id = image["Id"]
    if (not IMAGE_ID.fullmatch(image_id) or image["Os"] != "linux"
            or image["Architecture"] != "amd64" or image["Config"].get("Volumes")
            or image["Config"]["Labels"].get(ROLE) != role):
        raise Fault("IMAGE_MISMATCH", "Unexpected prebuilt image configuration")
    allowed=getattr(engine,"allowed",None)
    if isinstance(allowed,frozenset) and image_id not in allowed:
        return Image(role,error_code="IMAGE_NOT_APPROVED")
    expected = {}
    for layer in dict.fromkeys(("general", role)):
        for line in (_BUILD / f"{layer}.lock").read_text(encoding="utf-8").splitlines():
            name, version = line.split()[0].split("==")
            expected[name] = version
    scripts = {p.relative_to(_BUILD).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
               for p in _BUILD.rglob("*.py")}
    probe = engine.probe(role, image_id, deadline)
    code = None
    if (probe.get("package") != "_issue_agent_runtime" or probe["scripts"] != scripts
            or probe["python"] != "3.12.10"):
        code = "IMAGE_MISMATCH"
    elif probe["versions"] != expected or probe["import_errors"]:
        code = "DEPENDENCY_MISSING"
    return Image(role, image_id, probe["python"], probe["versions"], probe["import_errors"], code)


def check_images(engine=None) -> dict[str, Image]:
    engine = engine or DockerEngine()
    try:
        engine.identity(Deadline(time.monotonic() + 5, time.monotonic))
    except Exception:
        return {role: Image(role, error_code="ENGINE_OFFLINE") for role in ROLES}
    result = {}
    for role in ROLES:
        try:
            # Offline imports (especially SciPy) happen outside task time.
            result[role] = _check(engine, role, Deadline(time.monotonic() + 30, time.monotonic))
        except Fault as exc:
            if exc.code not in ("IMAGE_MISSING","IMAGE_MISMATCH","DEPENDENCY_MISSING","IMAGE_UNAVAILABLE"):
                return {r:Image(r,error_code=exc.code) for r in ROLES}
            result[role] = Image(role, error_code=exc.code)
        except Exception:
            return {r:Image(r,error_code="PROBE_FAILED") for r in ROLES}
    return result
