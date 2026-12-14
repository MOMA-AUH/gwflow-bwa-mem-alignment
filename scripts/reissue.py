"""One-time verified recovery of the original py_0 distributions."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import alignment_image as image
from release import channel_matches

PACKAGE = "gwflow-dna-read-alignment"
ENDPOINT = f"orgs/MOMA-AUH/packages/container/{PACKAGE}"
DIGEST = "sha256:61ed782f0fd262d4c9d9c99036ff8542cad204ad556269d922707355cc1184b1"
SIF = "f9f90749cb6d5d6ae55cbce8c89c0a1377ef5c6cfbfbfdb3e64fba306ea4cbcb"
TAG = "build-bea15e734bc6aaef7e6d1662710a1548ad5ad62fc327f4ac14c4741f03836056"
BUILDS = {
    "0.1.0": "6b38eb188a091c86e9a0b8c2d89bda32651a5c99871ef866cc866229b7386bd8",
    "0.1.1": "6b2b2a79724c9d8ebf761ae1f0ca36b100ac3b588b26e48028bdb11bd7c3e4d3",
}


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def package():
    result = subprocess.run(["gh", "api", ENDPOINT], text=True, capture_output=True)
    data = json.loads(result.stdout)
    if result.returncode and (str(data.get("status")) == "404" or "(HTTP 404)" in result.stderr):
        return None
    result.check_returncode()
    require(data["name"] == PACKAGE and data["package_type"] == "container", "Unexpected package")
    return data


def restore_image(work):
    phase = os.environ["PHASE"]
    local = work / "candidate/alignment.sif"
    require(image.checksum(local) == SIF, "Incorrect source image")
    image.test_image(local)
    info = package()
    if info and info["visibility"] == "public":
        versions = json.loads(subprocess.check_output(["gh", "api", ENDPOINT + "/versions"]))
        require(info["version_count"] == 1 and len(versions) == 1 and versions[0]["name"] == DIGEST
                and versions[0]["metadata"]["container"]["tags"] == [TAG], "Unexpected version or tags")
        require(image.resolve(TAG) == DIGEST, "Original digest changed")
        print("Verified sole public image and recovery copy", flush=True)
        if phase == "verify":
            return
        require(phase == "image", "Restore the image before replacing distributions")
        subprocess.run(["gh", "api", "-X", "DELETE", ENDPOINT], check=True)
        for _ in range(20):
            time.sleep(3)
            info = package()
            if info is None:
                break
    if info is None:
        require(phase == "image", "Image unavailable")
        image.transfer(["push", str(local), f"{image.REGISTRY}:{TAG}"])
        time.sleep(5)
        info = package()
    require(info and info["visibility"] == "private", "Expected private GHCR package")
    require(image.resolve(TAG) == DIGEST, "Restored manifest differs")
    image.pull(f"{image.REGISTRY}@{DIGEST}", work / "checked.sif", SIF)
    print("Verified private package, exact manifest, and cache-free authenticated download")


def restore_conda(work):
    require(os.getenv("ANACONDA_API_TOKEN"), "No upload credential")
    files = []
    for version, sha in BUILDS.items():
        name = f"{PACKAGE}-{version}-py_0.conda"
        path = work / version / name
        require(image.checksum(path) == sha, "Incorrect backup")
        record = dict(filename=name, version=version, build="py_0", conda_sha256=sha)
        channel_matches(record)  # Reject different content. Missing files can be recovered.
        files.append((path, record))
    for path, record in files:
        command = ["anaconda", "upload", "--user", "MOMA-AUH", "--label", "main",
                   "--no-progress", "--register"]
        exists = channel_matches(record)
        result = subprocess.run([*command, "--force" if exists else "--fail", str(path)])
        if result.returncode and not channel_matches(record):
            subprocess.run([*command, "--fail", str(path)], check=True)
        else:
            result.check_returncode()
        require(channel_matches(record), f"Missing {path.name}")
        print("Verified uploaded bytes", path.name)


if __name__ == "__main__":
    require(os.environ["GITHUB_REPOSITORY_ID"] == "1487135930" and
            os.environ["GITHUB_REF"] == "refs/tags/v-maintenance-private-ghcr" and
            os.environ["GITHUB_REF_PROTECTED"] == "true", "Wrong deployment target")
    require(time.time() < 1797465600, "Maintenance window closed")
    {"image": restore_image, "conda": restore_conda}[sys.argv[1]](Path(os.environ["RUNNER_TEMP"]))
