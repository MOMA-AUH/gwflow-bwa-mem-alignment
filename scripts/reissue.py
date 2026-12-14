"""One-time verified recovery of the original py_0 distributions."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import alignment_image as image
from release import channel_matches
from urllib.request import urlopen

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


def package(endpoint):
    result = subprocess.run(["gh", "api", endpoint], text=True, capture_output=True)
    if result.returncode and "(HTTP 404)" in result.stderr:
        return None
    result.check_returncode()
    data = json.loads(result.stdout)
    require(data["name"] == endpoint.split("/")[-1] and data["package_type"] == "container",
            "Unexpected package")
    return data


def check_version(endpoint):
    versions = json.loads(subprocess.check_output(["gh", "api", endpoint + "/versions"]))
    require(len(versions) == 1 and versions[0]["name"] == DIGEST
            and versions[0]["metadata"]["container"]["tags"] == [TAG], "Unexpected version or tags")


def restore_image(work):
    phase = os.environ["PHASE"]
    target = ENDPOINT + "-runtime"
    info = package(target)
    if info is None and phase == "prepare":
        local = work / "candidate/alignment.sif"
        require(image.checksum(local) == SIF, "Incorrect source image")
        image.test_image(local)
        image.transfer(["push", str(local), f"{image.REGISTRY}:{TAG}"])
        time.sleep(8)
        info = package(target)
        if info and info["visibility"] == "public":
            check_version(target)
            subprocess.run(["gh", "api", "-X", "DELETE", target], check=True)
            raise RuntimeError("New name also public. Removed the test copy.")
    require(info and info["visibility"] == "private", "Expected private runtime package")
    check_version(target)
    require(image.resolve(TAG) == DIGEST, "Restored manifest differs")
    image.pull(f"{image.REGISTRY}@{DIGEST}", work / "checked.sif", SIF)
    print("Verified private package, exact manifest, and cache-free authenticated download")
    if phase == "retire":
        old = package(ENDPOINT)
        if old is not None:
            require(old["visibility"] == "public" and old["version_count"] == 1, "Changed package")
            check_version(ENDPOINT)
            subprocess.run(["gh", "api", "-X", "DELETE", ENDPOINT], check=True)
            print("Deleted old public package")


def restore_conda(work):
    require(os.getenv("ANACONDA_API_TOKEN"), "No upload credential")
    files = []
    for version, sha in BUILDS.items():
        name = f"{PACKAGE}-{version}-py_0.conda"
        path = work / version / name
        backup = work / ("old-" + version) / name
        require(image.checksum(backup) == sha, "Incorrect backup")
        new = image.checksum(path)
        require(new != sha, "Unchanged build")
        original = dict(filename=name, version=version, build="py_0", conda_sha256=sha)
        record = dict(original, conda_sha256=new)
        with urlopen(f"https://api.anaconda.org/dist/MOMA-AUH/{PACKAGE}/{version}/noarch/{name}", timeout=60) as res:
            live = json.load(res)
        if live["sha256"] == new and channel_matches(record):
            continue
        require(channel_matches(original), "Unexpected distribution")
        files.append((path, record, backup, original))
    command = ["anaconda", "upload", "--user", "MOMA-AUH", "--label", "main",
               "--no-progress", "--register"]
    for path, record, backup, original in files:
        require(channel_matches(original), "Changed distribution")
        result = subprocess.run([*command, "--force", str(path)])
        if result.returncode:
            if not channel_matches(original):
                subprocess.run([*command, "--fail", str(backup)], check=True)
            result.check_returncode()
        for attempt in range(12):
            try:
                if channel_matches(record):
                    break
            except ValueError:
                pass
            time.sleep(5)
        require(channel_matches(record), f"Missing {path.name}")
        print("Verified uploaded bytes", path.name, record["conda_sha256"])


if __name__ == "__main__":
    ref = os.environ["GITHUB_REF"]
    require(os.environ["GITHUB_REPOSITORY_ID"] == "1487135930" and
            os.environ["GITHUB_REF_PROTECTED"] == "true", "Wrong deployment target")
    require(time.time() < 1797465600, "Maintenance window closed")
    if sys.argv[1] == "conda":
        require(ref == "refs/tags/v-maintenance-private-runtime", "Wrong deployment tag")
        restore_conda(Path(os.environ["RUNNER_TEMP"]))
    else:
        restore_image(Path(os.environ["RUNNER_TEMP"]))
