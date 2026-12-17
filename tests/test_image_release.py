import os
import subprocess

import pytest

from scripts.ci.image_index import platform_digest

AMD64 = {"platform": {"os": "linux", "architecture": "amd64"}, "digest": "sha256:" + "a" * 64}
ARM64 = {"platform": {"os": "linux", "architecture": "arm64"}, "digest": "sha256:" + "b" * 64}
ATTESTATION = {
    "platform": {"os": "unknown", "architecture": "unknown"},
    "annotations": {"vnd.docker.reference.type": "attestation-manifest"},
}


@pytest.mark.parametrize(("arch", "entry"), [("amd64", AMD64), ("arm64", ARM64)])
def test_selects_runtime_digest_ignoring_attestations(arch, entry):
    assert platform_digest({"manifests": [AMD64, ARM64, ATTESTATION]}, arch) == entry["digest"]


@pytest.mark.parametrize(
    "manifests",
    [
        [AMD64],
        [AMD64, ARM64, ARM64],
        [AMD64, {**ARM64, "digest": "sha256:bad"}],
        [AMD64, ARM64, {"platform": ATTESTATION["platform"], "digest": ARM64["digest"]}],
    ],
)
def test_rejects_invalid_index(manifests):
    with pytest.raises(ValueError):
        platform_digest({"manifests": manifests}, "amd64")


@pytest.mark.parametrize(
    ("message", "status", "expected_status", "expected_digest"),
    [
        (AMD64["digest"], 0, 0, AMD64["digest"]),
        ("ERROR: ghcr.io/example/m3:sha-test: not found", 1, 0, ""),
        ("ERROR: unexpected status 503", 1, 1, ""),
        ("invalid digest", 0, 1, ""),
    ],
)
def test_commit_tag_lookup(tmp_path, message, status, expected_status, expected_digest):
    docker = tmp_path / "docker"
    docker.write_text('#!/bin/sh\nprintf "%s\\n" "$DOCKER_MESSAGE"\nexit "$DOCKER_STATUS"\n')
    docker.chmod(0o755)
    result = subprocess.run(
        ["bash", "scripts/ci/commit-digest.sh"],
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "IMAGE": "ghcr.io/example/m3",
            "GITHUB_SHA": "test",
            "DOCKER_MESSAGE": message,
            "DOCKER_STATUS": str(status),
        },
        capture_output=True,
        text=True,
    )

    assert result.returncode == expected_status
    assert result.stdout.strip() == expected_digest


@pytest.mark.parametrize(
    ("tip", "existing", "expected_tags", "expected_status"),
    [
        ("test", "", ["sha-test", "develop"], 0),
        ("newer", "", ["sha-test"], 0),
        ("test", AMD64["digest"], ["develop"], 0),
        ("test", ARM64["digest"], [], 1),
    ],
)
def test_promotes_only_verified_current_commit(
    tmp_path, tip, existing, expected_tags, expected_status
):
    docker = tmp_path / "docker"
    docker.write_text("""#!/usr/bin/env bash
set -eu
case "$3" in
  inspect)
    if [[ -f "$TAG_DIR/${4##*:}" ]]; then
      cat "$TAG_DIR/${4##*:}"
    else
      echo "ERROR: $4: not found" >&2
      exit 1
    fi
    ;;
  create)
    printf '%s\\n' "${5##*:}" >> "$TAG_DIR/writes"
    printf '%s\\n' "${6##*@}" > "$TAG_DIR/${5##*:}"
    ;;
esac
""")
    docker.chmod(0o755)
    gh = tmp_path / "gh"
    gh.write_text("""#!/usr/bin/env bash
set -eu
test "$2" = "repos/example/m3/git/ref/heads/dev"
echo "$TIP"
""")
    gh.chmod(0o755)
    if existing:
        (tmp_path / "sha-test").write_text(existing + "\n")
    writes = tmp_path / "writes"
    writes.touch()

    result = subprocess.run(
        ["bash", "scripts/ci/promote-image.sh"],
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "IMAGE": "ghcr.io/example/m3",
            "GITHUB_REPOSITORY": "example/m3",
            "GITHUB_SHA": "test",
            "DIGEST": AMD64["digest"],
            "TAG_DIR": str(tmp_path),
            "TIP": tip,
            "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        },
        capture_output=True,
        text=True,
    )

    assert result.returncode == expected_status, result.stderr
    assert writes.read_text().splitlines() == expected_tags
