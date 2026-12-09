import io
import os
import pytest
import subprocess
import tarfile
from subprocess import CalledProcessError

from charmhelpers.core.unitdata import kv
from charmhelpers.core.hookenv import (
    goal_state as goal,
    relation_ids as mock_rids,
    remote_service_name as mock_remote,
)

from charms.layer import containerd
from unittest import mock


def test_get_sandbox_image():
    """Verify we return a sandbox image from the appropriate registry."""
    image_name = "pause:3.6"

    canonical_registry = "rocks.canonical.com:443/cdk"
    related_registry = "my.registry.com:5000"
    upstream_registry = "k8s.gcr.io"

    # No registry and no k8s in our goal-state: return the upstream image
    goal.return_value = {}
    assert containerd.get_sandbox_image() == "{}/{}".format(upstream_registry, image_name)

    # No registry and no goal-state: return upstream or canonical depending on remote units
    goal.side_effect = NotImplementedError()
    mock_rids.return_value = ["foo"]
    mock_remote.return_value = "not-kubernetes"
    assert containerd.get_sandbox_image() == "{}/{}".format(upstream_registry, image_name)

    mock_rids.return_value = ["foo"]
    mock_remote.return_value = "kubernetes-control-plane"
    assert containerd.get_sandbox_image() == "{}/{}".format(canonical_registry, image_name)

    # No registry with k8s in our goal-state: return the canonical image
    goal.return_value = {"relations": {"containerd": {"kubernetes-control-plane"}}}
    goal.side_effect = None
    assert containerd.get_sandbox_image() == "{}/{}".format(canonical_registry, image_name)

    # A related registry should return registry[url]/image
    kv().set("registry", {"url": related_registry})
    assert containerd.get_sandbox_image() == "{}/{}".format(related_registry, image_name)
    kv().pop("registry")


@mock.patch.object(containerd, "check_output")
def test_can_mount_cgroup2(mock_check_output):
    """Verifies the library method `can_mount_cgroup2`."""
    found = "cgroup2 on /sys/fs/cgroup type cgroup2 (rw,nosuid,nodev,noexec,relatime)"
    subprocess_failure = subprocess.CalledProcessError(
        returncode=1, cmd=["mount", "-t", "cgroup2"], stderr="mock error response"
    )

    mock_check_output.return_value = ""
    assert not containerd.can_mount_cgroup2()

    mock_check_output.return_value = found
    assert containerd.can_mount_cgroup2()

    mock_check_output.side_effect = subprocess_failure
    assert not containerd.can_mount_cgroup2()

    with pytest.raises(FileNotFoundError):
        mock_check_output.side_effect = FileNotFoundError("mount")
        containerd.can_mount_cgroup2()


DPKG_FIELDS = "Package: containerd.io\nVersion: 2.3.6-1~ubuntu.22.04~jammy\nArchitecture: amd64\n"


@pytest.fixture
def amd64():
    """Run as an amd64 machine."""
    with mock.patch.object(containerd, "arch", return_value="amd64"):
        yield


@pytest.fixture
def deb_file(tmp_path):
    """Provide a placeholder deb resource file."""
    path = tmp_path / "containerd-amd64.deb"
    path.write_bytes(b"deb")
    return path


@pytest.mark.usefixtures("amd64")
@mock.patch.object(containerd, "check_output", return_value=DPKG_FIELDS)
@mock.patch.object(containerd, "resource_get")
def test_resource_deb(mock_resource_get, mock_check_output, deb_file):
    """A valid single-arch deb is returned directly with the package it provides."""
    mock_resource_get.return_value = str(deb_file)
    assert containerd.resource_deb() == (deb_file, "containerd.io", "2.3.6-1~ubuntu.22.04~jammy")
    mock_resource_get.assert_called_once_with("containerd")


@pytest.mark.usefixtures("amd64")
@mock.patch.object(containerd, "check_output", return_value=DPKG_FIELDS)
@mock.patch.object(containerd, "resource_get")
def test_resource_deb_stages_deb_with_deb_extension(mock_resource_get, mock_check_output, tmp_path, monkeypatch):
    """A directly attached deb is fetched as containerd.tgz and staged under a .deb name for apt."""
    monkeypatch.setenv("CHARM_DIR", str(tmp_path / "charm"))
    resource = tmp_path / "containerd.tgz"
    resource.write_bytes(b"deb")
    mock_resource_get.return_value = str(resource)

    deb = containerd.resource_deb()
    assert deb.path == tmp_path / "charm" / "resources" / "containerd-deb" / "containerd.io.deb"
    assert deb.path.read_bytes() == b"deb"
    mock_check_output.assert_called_once()
    assert mock_check_output.call_args.args[0][2] == resource


@pytest.mark.usefixtures("amd64")
@mock.patch.object(containerd, "check_output", return_value=DPKG_FIELDS)
@mock.patch.object(containerd, "resource_get")
def test_resource_deb_from_multiarch_archive(mock_resource_get, mock_check_output, tmp_path, monkeypatch):
    """A multiarch tgz resource extracts the matching arch .deb and validates it."""
    monkeypatch.setenv("CHARM_DIR", str(tmp_path))
    archive = tmp_path / "containerd-multiarch.tgz"
    with tarfile.open(archive, "w:gz") as tar:
        for name, data in [("containerd-amd64.deb", b"amd64deb"), ("containerd-arm64.deb", b"arm64deb")]:
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    mock_resource_get.return_value = str(archive)

    deb = containerd.resource_deb()
    assert deb.package == "containerd.io"
    assert deb.version == "2.3.6-1~ubuntu.22.04~jammy"
    assert deb.path == tmp_path / "resources" / "containerd-deb" / "containerd-amd64.deb"
    assert deb.path.read_bytes() == b"amd64deb"
    containerd.remove_extracted_deb_dir()
    assert not (tmp_path / "resources" / "containerd-deb").exists()


@pytest.mark.usefixtures("amd64")
@mock.patch.object(containerd, "resource_get")
def test_resource_deb_archive_errors(mock_resource_get, tmp_path, monkeypatch):
    """Multiarch archives missing the host arch or unreadable members fail cleanly."""
    monkeypatch.setenv("CHARM_DIR", str(tmp_path))
    archive = tmp_path / "containerd-multiarch.tgz"
    with tarfile.open(archive, "w:gz") as tar:
        info = tarfile.TarInfo(name="containerd-arm64.deb")
        info.size = 3
        tar.addfile(info, io.BytesIO(b"deb"))
    mock_resource_get.return_value = str(archive)
    with pytest.raises(containerd.ResourceFailure, match="does not contain a .deb for amd64"):
        containerd.resource_deb()

    with (
        mock.patch.object(containerd.tarfile, "is_tarfile", return_value=True),
        mock.patch.object(containerd.tarfile, "open", side_effect=tarfile.TarError("corrupt")),
    ):
        with pytest.raises(containerd.ResourceFailure, match="not a valid deb or tar archive"):
            containerd.resource_deb()

    with (
        mock.patch.object(containerd.tarfile, "is_tarfile", return_value=True),
        mock.patch.object(containerd.tarfile, "open") as mock_open,
    ):
        member = tarfile.TarInfo(name="containerd-amd64.deb")
        tar_ctx = mock_open.return_value.__enter__.return_value
        tar_ctx.getmembers.return_value = [member]
        tar_ctx.extractfile.return_value = None
        with pytest.raises(containerd.ResourceFailure, match="Unable to read"):
            containerd.resource_deb()


@pytest.mark.usefixtures("amd64")
@mock.patch.object(containerd, "check_output")
@mock.patch.object(containerd, "resource_get")
def test_resource_deb_empty(mock_resource_get, mock_check_output, tmp_path):
    """An empty resource selects the archive package."""
    empty = tmp_path / "empty.deb"
    empty.touch()
    mock_resource_get.return_value = str(empty)
    assert containerd.resource_deb() is None
    mock_check_output.assert_not_called()


@pytest.mark.usefixtures("amd64")
@pytest.mark.parametrize(
    "get, fields, error",
    [
        (RuntimeError("boom"), None, "Error fetching"),
        (False, None, "Missing containerd"),
        (True, CalledProcessError(1, "dpkg-deb"), "not a valid deb"),
        (True, "Package: containerd.io\n", "missing required control fields"),
        (True, DPKG_FIELDS.replace("containerd.io", "docker-ce"), "provides docker-ce"),
        (True, DPKG_FIELDS.replace("amd64", "arm64"), "built for arm64"),
    ],
)
@mock.patch.object(containerd, "check_output")
@mock.patch.object(containerd, "resource_get")
def test_resource_deb_rejected(mock_resource_get, mock_check_output, get, fields, error, deb_file):
    """Resources which can't be installed are reported rather than half-installed."""
    mock_resource_get.side_effect = get if isinstance(get, Exception) else None
    mock_resource_get.return_value = str(deb_file) if get is True else get
    mock_check_output.side_effect = fields if isinstance(fields, Exception) else None
    mock_check_output.return_value = fields
    with pytest.raises(containerd.ResourceFailure, match=error):
        containerd.resource_deb()


@mock.patch.object(containerd, "check_output")
def test_installed_version(mock_check_output):
    """Only fully installed packages have a version."""
    mock_check_output.return_value = "ii 1.7.12-0ubuntu4"
    assert containerd.installed_version("containerd") == "1.7.12-0ubuntu4"
    mock_check_output.return_value = "hi 2.3.6-1~ubuntu.22.04~jammy"
    assert containerd.installed_version("containerd.io") == "2.3.6-1~ubuntu.22.04~jammy"
    mock_check_output.return_value = "rc 1.7.12-0ubuntu4"
    assert containerd.installed_version("containerd") is None
    mock_check_output.side_effect = CalledProcessError(1, "dpkg-query")
    assert containerd.installed_version("containerd") is None


@mock.patch.object(containerd, "installed_version", side_effect=lambda pkg: "1" if pkg == "containerd.io" else None)
def test_installed_packages(_installed_version):
    """Both package names are considered."""
    assert containerd.installed_packages() == ["containerd.io"]


@mock.patch.object(containerd, "Path")
@mock.patch.object(containerd, "run")
def test_remove_unowned_legacy_binaries(mock_run, mock_path, tmp_path):
    """Only legacy binaries which no package owns are removed."""
    for name in containerd.LEGACY_RESOURCE_BINARIES:
        (tmp_path / name).touch()
    (tmp_path / "containerd-stress").unlink()  # not present at all
    (tmp_path / "ctr").unlink()
    (tmp_path / "ctr").symlink_to(tmp_path / "gone")  # dangling symlinks are files too
    mock_path.side_effect = lambda _dir, name: tmp_path / name
    owned = {tmp_path / "containerd", tmp_path / "containerd-shim-runc-v2"}
    mock_run.side_effect = lambda cmd, **_: mock.Mock(returncode=0 if cmd[-1] in owned else 1)

    removed = containerd.remove_unowned_legacy_binaries()

    assert sorted(p.name for p in removed) == ["containerd-shim", "containerd-shim-runc-v1", "ctr"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["containerd", "containerd-shim-runc-v2"]


@mock.patch.object(containerd, "log")
@mock.patch.object(containerd, "Path")
@mock.patch.object(containerd, "run")
def test_remove_unowned_legacy_binaries_keeps_on_dpkg_error(mock_run, mock_path, mock_log, tmp_path):
    """A dpkg-query failure other than "not owned" never removes a binary."""
    (tmp_path / "containerd").touch()
    mock_path.side_effect = lambda _dir, name: tmp_path / name
    mock_run.return_value = mock.Mock(returncode=2)

    assert containerd.remove_unowned_legacy_binaries() == []

    assert (tmp_path / "containerd").exists()
    mock_log.assert_called_once()


def test_remove_legacy_unpack_dir(tmp_path, monkeypatch):
    """The old unpack dir is removed, and its absence is fine."""
    monkeypatch.setenv("CHARM_DIR", str(tmp_path))
    containerd.remove_legacy_unpack_dir()
    stale = tmp_path / "resources" / "containerd" / "amd64" / "bin"
    stale.mkdir(parents=True)
    containerd.remove_legacy_unpack_dir()
    assert not (tmp_path / "resources" / "containerd").exists()
    assert (tmp_path / "resources").exists()


@mock.patch.object(containerd, "check_output", return_value=b"arm64\n")
def test_arch(mock_check_output):
    """The dpkg architecture is reported and cached."""
    containerd.arch.cache_clear()
    assert containerd.arch() == "arm64"
    assert containerd.arch() == "arm64"
    mock_check_output.assert_called_once_with(["dpkg", "--print-architecture"])
    containerd.arch.cache_clear()


@pytest.mark.usefixtures("amd64")
@pytest.mark.parametrize("cut", (5, 1000), ids=("truncated header", "truncated body"))
@mock.patch.object(containerd, "resource_get")
def test_resource_deb_truncated_archive(mock_resource_get, cut, tmp_path, monkeypatch):
    """A truncated gzip resource is reported instead of raising out of the hook."""
    monkeypatch.setenv("CHARM_DIR", str(tmp_path))
    full = io.BytesIO()
    with tarfile.open(fileobj=full, mode="w:gz") as tar:
        payload = os.urandom(100_000)
        info = tarfile.TarInfo(name="containerd-amd64.deb")
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    archive = tmp_path / "containerd.tgz"
    archive.write_bytes(full.getvalue()[:cut])
    mock_resource_get.return_value = str(archive)
    with pytest.raises(containerd.ResourceFailure, match="truncated archive"):
        containerd.resource_deb()
