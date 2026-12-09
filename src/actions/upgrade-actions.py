#!/usr/local/sbin/charm-env python3

import os
import sys

from charmhelpers.core.hookenv import (
    action_set,
    action_get,
    action_fail,
    config,
)

from charmhelpers.fetch import apt_update

from charmhelpers.fetch.ubuntu_apt_pkg import PkgVersion

from charmhelpers.core.host import service_restart

from charms.reactive import is_state, remove_state

from charms.layer.containerd import PACKAGES, ResourceFailure, installed_packages, installed_version, resource_deb

from reactive.containerd import CONTAINERD_PACKAGE, apt_packages, reinstall_containerd, install_nvidia_drivers


class ActionError(Exception):
    """Exception raised for action errors."""

    pass


def _installed_containerd_version():
    """Return the version of the installed containerd package, whichever of the supported packages it is."""
    return next(filter(None, map(installed_version, installed_packages())), "0.not-installed.0")


def _gpu_packages():
    """Return list of packages required for specific gpu support."""
    if is_state("containerd.nvidia.ready"):
        return config("nvidia_apt_packages").split()
    return []


def _package_list(containerd, gpu):
    package_list = []
    if not containerd and not gpu:
        raise ActionError("Must select at-least one of container and gpu")

    if containerd:
        package_list += [CONTAINERD_PACKAGE]

    if gpu and _gpu_packages():
        package_list += _gpu_packages()

    return set(package_list)


def _attached_deb(containerd):
    """Return the attached containerd deb, which reinstall_containerd installs, or None if the resource is empty."""
    if not containerd:
        return None
    try:
        return resource_deb()
    except ResourceFailure as e:
        raise ActionError(str(e)) from e


def _report(result, key, available, installed):
    available, installed = map(PkgVersion, (available, installed))
    result[f"{key}.available"] = available.version
    result[f"{key}.installed"] = installed.version
    result[f"{key}.upgrade-available"] = available > installed


def _dry_run(containerd, gpu):
    """Determine if a new package is available."""
    apt_update(fatal=True)
    deb = _attached_deb(containerd)
    package_list = _package_list(containerd, gpu)
    # an attached deb pins the target, so apt's candidate isn't what gets installed
    search = apt_packages(package_list - {CONTAINERD_PACKAGE} if deb else package_list)
    for name in package_list:
        if name not in search and not (deb and name == CONTAINERD_PACKAGE):
            raise ActionError(f"Package '{name}' not found in apt.")

    result = {}
    if deb:
        _report(result, CONTAINERD_PACKAGE, deb.version, _installed_containerd_version())
    for name, pkg in search.items():
        if name == CONTAINERD_PACKAGE:
            current_ver = _installed_containerd_version()
        elif name in PACKAGES:
            continue  # wildcard match of another installed containerd package, reported as containerd
        else:
            current_ver = pkg.current_ver.ver_str if pkg.current_ver else "0.not-installed.0"
        # there could be a package not install with a current version, assume it needs updating?
        _report(result, name, pkg.version, current_ver)
    return result


def _upgrade(containerd, gpu):
    """Perform actual upgrade."""
    if not containerd and not gpu:
        raise ActionError("Must select at-least one of container and gpu")

    upgrade_list = _dry_run(containerd, gpu)
    force_gpu_upgrade = False
    try:
        pkg = CONTAINERD_PACKAGE
        if upgrade_list.get(f"{pkg}.upgrade-available"):
            if not reinstall_containerd():
                raise ActionError("Failed to upgrade containerd")
            upgrade_list[f"{pkg}.upgrade-complete"] = True

        if gpu and action_get().get("force") and is_state("containerd.nvidia.ready"):
            force_gpu_upgrade = True

        if any(upgrade_list.get(f"{pkg}.upgrade-available") for pkg in _gpu_packages()) or force_gpu_upgrade:
            install_nvidia_drivers(reconfigure=False)
            for pkg in _gpu_packages():
                upgrade_list[f"{pkg}.upgrade-complete"] = True

        if any(upgrade_list.get(f"{pkg}.upgrade-complete") for pkg in upgrade_list):
            service_restart(CONTAINERD_PACKAGE)
            remove_state("containerd.version-published")

        return upgrade_list

    except Exception as e:
        raise ActionError("Failed to complete upgrades") from e


def upgrade_main(containerd, gpu):
    """Upgrade containerd to the latest in apt."""
    dry_run = action_get().get("dry-run")

    try:
        if dry_run:
            result = _dry_run(containerd, gpu)
        else:
            result = _upgrade(containerd, gpu)
        action_set(result)
    except ActionError as ae:
        action_fail(str(ae))


def main(args):
    """Begin the upgrade action."""
    action_name = os.path.basename(args[0])
    if action_name == "upgrade-containerd":
        upgrade_main(True, False)
    elif action_name == "upgrade-packages":
        containerd = action_get().get("containerd")
        gpu = action_get().get("gpu")
        upgrade_main(containerd, gpu)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
