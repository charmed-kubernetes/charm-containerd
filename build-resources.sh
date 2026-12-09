#!/usr/bin/env bash
# Fetch the containerd .deb packages for each arch and bundle them into containerd-multiarch.tgz.
#
# Upstream does not publish .debs, so the exact VERSION is looked up through apt (signature and
# hash verified) in the Ubuntu archive (package `containerd`) first, then in the Launchpad builds
# for SERIES (SHA-256 verified, including uploads since superseded in the archive), then in
# Docker's apt repository (package `containerd.io`). The build fails if none has VERSION.
#
# SERIES defaults to noble, whose last containerd 1.7.x (1.7.28) was superseded by 2.x and is
# only on Launchpad; its .deb also installs on jammy. DOCKER_SERIES defaults to jammy for
# fallback lookups.

set -eux
VERSION="${VERSION:-1.7.28}"
SERIES="${SERIES:-noble}"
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

# fetch_lp <arch>: download the newest containerd=VERSION-* built for SERIES on Launchpad into $PWD
fetch_lp() {
    local arch="$1" lp="https://api.launchpad.net/devel/ubuntu"
    local json versions pub
    json="$(wget -q -O- "$lp/+archive/primary?ws.op=getPublishedBinaries&binary_name=containerd&exact_match=true&distro_arch_series=$lp/$SERIES/$arch&ws.size=300")" || exit 1
    versions="$(python3 -c '
import json, sys
v = sys.argv[1]
for e in json.load(sys.stdin)["entries"]:
    ver = e["binary_package_version"]
    if (ver.startswith(v + "-") or ver.startswith(v + "+")) and e["pocket"] != "Proposed" \
            and e["status"] in ("Published", "Superseded"):
        print(ver, e["self_link"])
' "$VERSION" <<< "$json")" || exit 1
    pub="$(sort -V <<< "$versions" | tail -n1)"
    [ -n "$pub" ] || return 1
    local meta
    meta="$(wget -q -O- "${pub#* }?ws.op=binaryFileUrls&include_meta=true" \
        | python3 -c 'import json, sys; f = json.load(sys.stdin)[0]; print(f["sha256"], f["url"])')" || exit 1
    wget -q "${meta#* }" || exit 1
    echo "${meta%% *}  $(basename "${meta#* }")" | sha256sum -c || exit 1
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
         fetch_lp "$arch" ||
         fetch_deb "$arch" docker "$docker_sources" containerd.io)
    mv "$temp_dir/$arch"/*.deb "$temp_dir/debs/containerd-$arch.deb"
done
tar -czvf containerd-multiarch.tgz -C "$temp_dir/debs" .
