import importlib.machinery
import importlib.util
import unittest.mock as mock
from pathlib import Path

import pytest

from charms.layer import containerd as containerd_lib

ACTION = Path(__file__).parents[2] / "src" / "actions" / "upgrade-actions.py"


class PkgVersion:
    """Numeric stand-in for charmhelpers' PkgVersion, which the unit test environment mocks."""

    def __init__(self, version):
        """Parse the numeric parts of the version."""
        self.version = version
        self.key = tuple(int(part) for part in version.split(".") if part.isdigit()) or (0,)

    def __gt__(self, other):
        """Compare numerically."""
        return self.key > other.key


@pytest.fixture
def upgrade():
    """Import the upgrade action script as a module."""
    loader = importlib.machinery.SourceFileLoader("upgrade_actions", str(ACTION))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    with mock.patch.object(module, "apt_update"), mock.patch.object(module, "PkgVersion", PkgVersion):
        yield module


def _apt_pkg(version, current=None):
    return mock.Mock(version=version, current_ver=mock.Mock(ver_str=current) if current else None)


def _deb(version, package="containerd"):
    return containerd_lib.Deb(Path("/charm/resources/containerd-deb/containerd.deb"), package, version)


def test_dry_run_reports_attached_deb_not_apt_candidate(upgrade):
    """An attached deb pins the target, so a newer apt candidate isn't reported as available."""
    with (
        mock.patch.object(upgrade, "resource_deb", return_value=_deb("1.7.29")),
        mock.patch.object(upgrade, "installed_version", return_value="1.7.29"),
        mock.patch.object(upgrade, "installed_packages", return_value=["containerd"]),
        mock.patch.object(upgrade, "apt_packages", return_value={}) as apt_packages,
    ):
        result = upgrade._dry_run(True, False)
    apt_packages.assert_called_once_with(set())
    assert result == {
        "containerd.available": "1.7.29",
        "containerd.installed": "1.7.29",
        "containerd.upgrade-available": False,
    }


def test_dry_run_attached_deb_newer_than_installed(upgrade):
    """A newer attached deb is reported as an available upgrade."""
    with (
        mock.patch.object(upgrade, "resource_deb", return_value=_deb("2.3.6", "containerd.io")),
        mock.patch.object(upgrade, "installed_version", return_value="1.7.29"),
        mock.patch.object(upgrade, "installed_packages", return_value=["containerd"]),
        mock.patch.object(upgrade, "apt_packages", return_value={"nvidia": _apt_pkg("1", "1")}),
        mock.patch.object(upgrade, "_gpu_packages", return_value=["nvidia"]),
    ):
        result = upgrade._dry_run(True, True)
    assert result["containerd.available"] == "2.3.6"
    assert result["containerd.upgrade-available"] is True
    assert result["nvidia.upgrade-available"] is False


def test_dry_run_empty_resource_uses_apt_candidate(upgrade):
    """Without an attached deb the apt candidate is the upgrade target."""
    with (
        mock.patch.object(upgrade, "resource_deb", return_value=None),
        mock.patch.object(upgrade, "installed_version", return_value="1.7.29"),
        mock.patch.object(upgrade, "installed_packages", return_value=["containerd"]),
        mock.patch.object(upgrade, "apt_packages", return_value={"containerd": _apt_pkg("1.7.30", "1.7.29")}),
    ):
        result = upgrade._dry_run(True, False)
    assert result["containerd.available"] == "1.7.30"
    assert result["containerd.installed"] == "1.7.29"
    assert result["containerd.upgrade-available"] is True


def test_dry_run_empty_resource_with_docker_package_installed(upgrade):
    """The archive candidate is the target even when containerd.io is what's installed."""
    with (
        mock.patch.object(upgrade, "resource_deb", return_value=None),
        mock.patch.object(upgrade, "installed_version", return_value="1.7.0"),
        mock.patch.object(upgrade, "installed_packages", return_value=["containerd.io"]),
        mock.patch.object(
            upgrade,
            "apt_packages",
            return_value={"containerd": _apt_pkg("1.7.30"), "containerd.io": _apt_pkg("1.7.0", "1.7.0")},
        ) as apt_packages,
    ):
        result = upgrade._dry_run(True, False)
    apt_packages.assert_called_once_with({"containerd"})
    assert result == {
        "containerd.available": "1.7.30",
        "containerd.installed": "1.7.0",
        "containerd.upgrade-available": True,
    }


def test_dry_run_missing_apt_package(upgrade):
    """A package which apt doesn't know about fails the action."""
    with (
        mock.patch.object(upgrade, "resource_deb", return_value=None),
        mock.patch.object(upgrade, "installed_packages", return_value=[]),
        mock.patch.object(upgrade, "apt_packages", return_value={}),
        pytest.raises(upgrade.ActionError, match="not found in apt"),
    ):
        upgrade._dry_run(True, False)


def test_dry_run_unusable_resource(upgrade):
    """An unusable resource fails the action with the resource error."""
    with (
        mock.patch.object(upgrade, "resource_deb", side_effect=containerd_lib.ResourceFailure("bad deb")),
        pytest.raises(upgrade.ActionError, match="bad deb"),
    ):
        upgrade._dry_run(True, False)


def test_upgrade_installs_what_dry_run_reports(upgrade):
    """The upgrade only runs when the attached deb is newer than what's installed."""
    with (
        mock.patch.object(upgrade, "_dry_run", return_value={"containerd.upgrade-available": False}),
        mock.patch.object(upgrade, "reinstall_containerd") as reinstall,
        mock.patch.object(upgrade, "_gpu_packages", return_value=[]),
    ):
        result = upgrade._upgrade(True, False)
    reinstall.assert_not_called()
    assert "containerd.upgrade-complete" not in result
