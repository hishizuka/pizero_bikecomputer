#!/bin/bash
# Install Tailcat on Raspberry Pi OS without configuring a listener or keys.
set -euo pipefail

repository=https://github.com/tailscale/tailcat
destination=/usr/local/bin/tailcat

for binary in "$destination" /usr/bin/tailcat; do
    if [[ -x "$binary" ]] && "$binary" --help >/dev/null 2>&1; then
        echo "Tailcat is already installed at $binary."
        exit 0
    fi
done

arch=$(dpkg --print-architecture)
case "$arch" in
    arm64|amd64) asset_arch=$arch ;;
    armhf)
        case "$(uname -m)" in
            armv6*) asset_arch=armv6 ;;
            *) asset_arch=armv7 ;;
        esac
        ;;
    *)
        echo "Tailcat installation does not support the $arch architecture." >&2
        exit 1
        ;;
esac

if ! command -v curl >/dev/null; then
    sudo apt install -y curl
fi

work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
cd "$work"

download() {
    local url=$1 filename=$2 digest=$3
    if [[ ! "$digest" =~ ^[[:xdigit:]]{64}$ ]]; then
        echo "No valid SHA-256 checksum was published for $filename." >&2
        return 1
    fi
    curl -fLsS --retry 3 --output "$filename" "$url"
    if ! printf '%s  %s\n' "$digest" "$filename" | sha256sum --check --status; then
        echo "The checksum for $filename did not match." >&2
        return 1
    fi
}

# Resolve the tag and its checksum together so a new release cannot mix the two.
release_json=$(curl -fLsS --retry 3 -H 'Accept: application/vnd.github+json' \
    https://api.github.com/repos/tailscale/tailcat/releases/latest)
release=$(python3 -c '
import json
import sys

release = json.load(sys.stdin)
tag = release["tag_name"]
version = tag.removeprefix("v")
archive = f"tailcat_{version}_linux_{sys.argv[1]}.tar.gz"
asset = next((asset for asset in release["assets"] if asset["name"] == archive), None)
print(tag, archive, (asset.get("digest") or "-") if asset is not None else "")
' "$asset_arch" <<< "$release_json")
read -r tag archive release_digest <<< "$release"

if [[ -n "$release_digest" ]]; then
    download "$repository/releases/download/$tag/$archive" "$archive" "${release_digest#sha256:}"
    tar -xzf "$archive" tailcat
elif [[ "$asset_arch" == armv6 ]]; then
    go_json=$(curl -fLsS --retry 3 'https://go.dev/dl/?mode=json')
    go_release=$(python3 -c '
import json
import sys

for release in json.load(sys.stdin):
    if not release["stable"]:
        continue
    for archive in release["files"]:
        if (archive["os"], archive["arch"], archive["kind"]) == ("linux", "armv6l", "archive"):
            print(archive["filename"], archive["sha256"])
            sys.exit()
sys.exit("No stable Go toolchain is available for Linux ARMv6.")
' <<< "$go_json")
    read -r go_archive go_checksum <<< "$go_release"
    download "https://go.dev/dl/$go_archive" "$go_archive" "$go_checksum"
    tar -xzf "$go_archive"
    git clone --quiet --depth 1 --branch "$tag" "$repository.git" source
    echo "Building Tailcat $tag for ARMv6. This can take a while on a Pi Zero."
    (
        cd source
        GOOS=linux GOARCH=arm GOARM=6 CGO_ENABLED=0 GOTOOLCHAIN=local \
            GOPATH="$work/gopath" GOCACHE="$work/gocache" \
            "$work/go/bin/go" build -p 1 -trimpath -tags "$(cat build-tags.txt)" \
            -ldflags "-s -w -X main.version=$tag" -o "$work/tailcat" ./cmd/tailcat
    )
else
    echo "Tailcat $tag does not publish a Linux $asset_arch archive." >&2
    exit 1
fi

./tailcat --help >/dev/null 2>&1
sudo install -m 0755 ./tailcat "$destination"
echo "Tailcat $tag installed at $destination."
