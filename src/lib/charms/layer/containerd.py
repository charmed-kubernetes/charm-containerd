import os
import shutil
import traceback

from charmhelpers.core import hookenv, unitdata
from charmhelpers.core.hookenv import resource_get, log
from functools import lru_cache
from pathlib import Path
from subprocess import check_output, run, CalledProcessError, DEVNULL
from typing import List, NamedTuple, Optional

# Ubuntu archive package, and Docker's apt repository package which can be attached as a resource.
PACKAGES = ("containerd", "containerd.io")

# Files the former tarball resource copied over the packaged binaries.
LEGACY_RESOURCE_BINARIES = (
    "containerd",
    "containerd-shim",
    "containerd-shim-runc-v1",
    "containerd-shim-runc-v2",
    "containerd-stress",
    "ctr",
)


class Deb(NamedTuple):
    """A local .deb file and the package it provides."""

    path: Path
    package: str
    version: str


@lru_cache()
def arch():
    """Determine current machine's arch."""
    return check_output(["dpkg", "--print-architecture"]).decode().strip()


class ResourceFailure(Exception):
    """Custom exception to raise when resource isn't viable."""

    pass


def can_mount_cgroup2() -> bool:
    """Determine if it's possible to mount cgroup2 type filesystems."""
    try:
        stdout = check_output(["mount", "-t", "cgroup2"], text=True)
    except CalledProcessError:
        msg = "Failed to find mount type cgroup2\n" + traceback.format_exc()
        log(msg, level=hookenv.ERROR)
        return False
    return "type cgroup2" in stdout


def resource_deb() -> Optional[Deb]:
    """Return the validated containerd .deb resource for this arch, or None if the resource is empty."""
    name = f"containerd-{arch()}"
    try:
        path = resource_get(name)
    except Exception:
        raise ResourceFailure(f"Error fetching the {name} resource.")

    if not path:
        raise ResourceFailure(f"Missing {name} resource.")

    path = Path(path)
    if path.stat().st_size == 0:
        return None

    try:
        out = check_output(["dpkg-deb", "-f", path, "Package", "Version", "Architecture"], text=True, stderr=DEVNULL)
    except CalledProcessError:
        raise ResourceFailure(f"The {name} resource is not a valid deb")
    fields = dict(line.split(": ", 1) for line in out.splitlines())
    if fields["Package"] not in PACKAGES:
        raise ResourceFailure(f"The {name} resource provides {fields['Package']}, expected {' or '.join(PACKAGES)}")
    if fields["Architecture"] not in (arch(), "all"):
        raise ResourceFailure(f"The {name} resource is built for {fields['Architecture']}")
    return Deb(path, fields["Package"], fields["Version"])


def installed_version(package: str) -> Optional[str]:
    """Return the installed version of a package, or None if it isn't installed."""
    try:
        out = check_output(["dpkg-query", "-W", "-f=${db:Status-Abbrev}${Version}", package], text=True, stderr=DEVNULL)
    except CalledProcessError:
        return None
    return out[3:] if out.startswith("ii ") else None


def installed_packages() -> List[str]:
    """Return the containerd packages which are currently installed."""
    return [pkg for pkg in PACKAGES if installed_version(pkg)]


def remove_unowned_legacy_binaries() -> List[Path]:
    """Remove binaries copied to /usr/bin by the former tarball resource which no package owns."""
    removed = []
    for name in LEGACY_RESOURCE_BINARIES:
        path = Path("/usr/bin", name)
        if not path.is_file() and not path.is_symlink():
            continue
        if run(["dpkg-query", "-S", path], stdout=DEVNULL, stderr=DEVNULL).returncode != 0:
            path.unlink()
            removed.append(path)
    return removed


def remove_legacy_unpack_dir():
    """Remove the directory the former tarball resource was unpacked into."""
    shutil.rmtree(Path(os.environ["CHARM_DIR"], "resources", "containerd"), ignore_errors=True)


def get_sandbox_image():
    """
    Return the container image location for the sandbox_image.

    Set an appropriate sandbox image based on known registries. Precedence should be:
    - related docker-registry
    - default charmed k8s registry (if related to kubernetes)
    - upstream

    :return: str container image location
    """
    db = unitdata.kv()
    canonical_registry = "ghcr.io/canonical/cdk"
    upstream_registry = "k8s.gcr.io"

    docker_registry = db.get("registry", None)
    if docker_registry:
        sandbox_registry = docker_registry["url"]
    else:
        try:
            deployment = hookenv.goal_state()
        except NotImplementedError:
            relations = []
            for rid in hookenv.relation_ids("containerd"):
                relations.append(hookenv.remote_service_name(rid))
        else:
            relations = deployment.get("relations", {}).get("containerd", {})

        if any(
            k in relations
            for k in (
                "kubernetes-control-plane",
                "kubernetes-master",  # wokeignore:rule=master
                "kubernetes-worker",
            )
        ):
            sandbox_registry = canonical_registry
        else:
            sandbox_registry = upstream_registry

    return "{}/pause:3.6".format(sandbox_registry)
