"""Validate the runtime manifests and print the requested platform digest."""

import json
import re
import sys


def platform_digest(index, arch):
    manifests = {}
    for entry in index["manifests"]:
        platform = entry["platform"]
        if (
            (platform["os"], platform["architecture"]) == ("unknown", "unknown")
            and entry.get("annotations", {}).get("vnd.docker.reference.type")
            == "attestation-manifest"
        ):
            continue
        key = (platform["os"], platform["architecture"])
        digest = entry["digest"]
        if key in manifests or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ValueError(f"Duplicate platform or invalid digest: {entry}")
        manifests[key] = digest

    if manifests.keys() != {("linux", "amd64"), ("linux", "arm64")}:
        raise ValueError(f"Unexpected runtime platforms: {list(manifests)}")
    return manifests["linux", arch]


if __name__ == "__main__":
    print(platform_digest(json.load(sys.stdin), sys.argv[1]))
