import os
import shutil
import tarfile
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


def _deb_staging_dir() -> Path:
    """Return the directory where the .deb to install is staged."""
    return Path(os.environ["CHARM_DIR"], "resources", "containerd-deb")


def _extract_deb_from_archive(archive: Path) -> Path:
    """Extract the matching architecture .deb from a multiarch tarball into a clean directory."""
    target_arch = arch()
    extract_dir = _deb_staging_dir()
    shutil.rmtree(extract_dir, ignore_errors=True)
    extract_dir.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(archive, "r:*") as tar:
            members = [m for m in tar.getmembers() if m.isfile() and m.name.endswith(".deb")]
            matched = next((m for m in members if target_arch in Path(m.name).name), None)
            if not matched:
                raise ResourceFailure(f"The containerd resource archive does not contain a .deb for {target_arch}")
            dest = extract_dir / Path(matched.name).name
            src = tar.extractfile(matched)
            if src is None:
                raise ResourceFailure(f"Unable to read {matched.name} from the containerd resource archive")
            with src, dest.open("wb") as out:
                shutil.copyfileobj(src, out)
            return dest
    except tarfile.TarError:
        raise ResourceFailure("The containerd resource is not a valid deb or tar archive")


def resource_deb() -> Optional[Deb]:
    """Return the validated containerd .deb for this arch from the containerd resource, or None if empty."""
    try:
        path = resource_get("containerd")
    except Exception:
        raise ResourceFailure("Error fetching the containerd resource.")

    if not path:
        raise ResourceFailure("Missing containerd resource.")

    path = Path(path)
    if path.stat().st_size == 0:
        return None

    try:
        if tarfile.is_tarfile(path):
            path = _extract_deb_from_archive(path)
    except EOFError:
        raise ResourceFailure("The containerd resource is a truncated archive")

    try:
        out = check_output(["dpkg-deb", "-f", path, "Package", "Version", "Architecture"], text=True, stderr=DEVNULL)
    except CalledProcessError:
        raise ResourceFailure("The containerd resource is not a valid deb")
    fields = dict(line.split(": ", 1) for line in out.splitlines() if ": " in line)
    package, version, deb_arch = fields.get("Package"), fields.get("Version"), fields.get("Architecture")
    if not (package and version and deb_arch):
        raise ResourceFailure("The containerd resource is missing required control fields")
    if package not in PACKAGES:
        raise ResourceFailure(f"The containerd resource provides {package}, expected {' or '.join(PACKAGES)}")
    if deb_arch not in (arch(), "all"):
        raise ResourceFailure(f"The containerd resource is built for {deb_arch}")
    if path.suffix != ".deb":
        # apt-get only installs local files named *.deb, and the resource is fetched as containerd.tgz
        staged_dir = _deb_staging_dir()
        shutil.rmtree(staged_dir, ignore_errors=True)
        staged_dir.mkdir(parents=True, exist_ok=True)
        staged = staged_dir / f"{package}.deb"
        shutil.copyfile(path, staged)
        path = staged
    return Deb(path, package, version)


def installed_version(package: str) -> Optional[str]:
    """Return the installed version of a package, or None if it isn't installed."""
    try:
        out = check_output(["dpkg-query", "-W", "-f=${db:Status-Abbrev}${Version}", package], text=True, stderr=DEVNULL)
    except CalledProcessError:
        return None
    return out[3:] if out[:3] in ("ii ", "hi ") else None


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
        returncode = run(["dpkg-query", "-S", path], stdout=DEVNULL, stderr=DEVNULL).returncode
        if returncode == 1:  # 1 is "no package owns it", anything else is a dpkg error
            path.unlink()
            removed.append(path)
        elif returncode != 0:
            log(f"Keeping {path}: dpkg-query failed with {returncode}", level=hookenv.WARNING)
    return removed


def remove_legacy_unpack_dir():
    """Remove the directory the former tarball resource was unpacked into."""
    shutil.rmtree(Path(os.environ["CHARM_DIR"], "resources", "containerd"), ignore_errors=True)


def remove_extracted_deb_dir():
    """Remove the directory where the .deb from the multiarch resource archive is extracted."""
    shutil.rmtree(_deb_staging_dir(), ignore_errors=True)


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
    canonical_registry = "rocks.canonical.com:443/cdk"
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
