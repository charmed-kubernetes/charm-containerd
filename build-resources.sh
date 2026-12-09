#!/usr/bin/env bash
# Fetch the containerd .deb packages for each arch and bundle them into containerd-multiarch.tgz.
#
# Upstream does not publish .debs, so the exact VERSION is looked up through apt (signature and
# hash verified) in the Ubuntu archive (package `containerd`) first, then in Docker's apt
# repository (package `containerd.io`). The build fails if neither has VERSION.
#
# SERIES defaults to stonking (Ubuntu 26.10) for containerd 2.3.x; its .deb also installs on
# jammy and noble. DOCKER_SERIES defaults to jammy for fallback lookups.

set -eux
VERSION="${VERSION:-1.7.36}"
SERIES="${SERIES:-stonking}"
DOCKER_SERIES="${DOCKER_SERIES:-jammy}"
ARCH="${ARCH:-amd64 arm64}"

temp_dir="$(readlink -f build-resources.tmp)"
rm -rf "$temp_dir"
mkdir "$temp_dir"
trap 'rm -rf "$temp_dir"' EXIT
mkdir "$temp_dir/debs"

docker_key="$temp_dir/docker.asc"
wget -q -O "$docker_key" https://download.docker.com/linux/ubuntu/gpg

# fetch_deb <arch> <name> <sources.list line(s)> <package>: download <package>=VERSION-* into $PWD
fetch_deb() {
    local arch="$1" name="$2" sources="$3" package="$4"
    local root="$temp_dir/apt-$name-$arch"
    mkdir -p "$root/lists/partial"
    echo "$sources" > "$root/sources.list"
    local apt=(-o "Dir::State=$root" -o "Dir::State::status=/dev/null" -o "Dir::Cache=$root/cache"
               -o "Dir::Etc::sourcelist=$root/sources.list" -o "Dir::Etc::sourceparts=/dev/null"
               -o "APT::Architecture=$arch" -o "Debug::NoLocking=1"
               -o "Acquire::Languages=none" -o "Acquire::IndexTargets::deb::Contents-deb::DefaultEnabled=false")
    apt-get "${apt[@]}" update || exit 1
    local version
    version="$(apt-cache "${apt[@]}" madison "$package" \
        | awk -F' [|] ' -v v="$VERSION" 'index($2, v "-") == 1 || index($2, v "+") == 1 {print $2}' \
        | sort -V | tail -n1)"
    [ -n "$version" ] || return 1
    apt-get "${apt[@]}" download "$package=$version" || exit 1
}

for arch in $ARCH; do
    case "$arch" in
        amd64) mirror="https://archive.ubuntu.com/ubuntu" ;;
        *) mirror="https://ports.ubuntu.com/ubuntu-ports" ;;
    esac
    ubuntu="deb [arch=$arch signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg] $mirror"
    ubuntu_sources="$ubuntu $SERIES main universe"
    if [ "$SERIES" != "stonking" ]; then
        ubuntu_sources="$ubuntu_sources
$ubuntu $SERIES-updates main universe
$ubuntu $SERIES-security main universe"
    fi
    docker_sources="deb [arch=$arch signed-by=$docker_key] https://download.docker.com/linux/ubuntu $DOCKER_SERIES stable"

    mkdir "$temp_dir/$arch"
    (cd "$temp_dir/$arch"
     fetch_deb "$arch" ubuntu "$ubuntu_sources" containerd ||
         fetch_deb "$arch" docker "$docker_sources" containerd.io)
    mv "$temp_dir/$arch"/*.deb "$temp_dir/debs/containerd-$arch.deb"
done
tar -czvf containerd-multiarch.tgz -C "$temp_dir/debs" .
