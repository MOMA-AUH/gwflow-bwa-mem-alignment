"""Build the native SIF or reuse its GHCR fingerprint, then verify digest pulls."""

import base64
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
CONTEXT = ROOT / "images/runtime"
NAME = "moma-auh/gwflow-bwa-mem-dna-alignment"
REGISTRY = f"oras://ghcr.io/{NAME}"
BUILD_OPTIONS = ["--arch", "amd64", "--disable-cache"]
SHA = r"[0-9a-f]{64}"


def checksum(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def environment_locks():
    """Collect the lock and expected package hashes for each prefix."""
    locks = {}
    for env in sorted((CONTEXT / "envs").iterdir()):
        if not env.is_dir() or not re.fullmatch(r"[a-z][a-z0-9_-]*", env.name):
            raise ValueError(f"Invalid environment directory: {env}")
        lock = env / "conda-linux-64.lock"
        if not (env / "environment.yml").is_file() or not lock.is_file():
            raise ValueError(f"{env.name} requires environment.yml and {lock.name}")
        lines = lock.read_text().splitlines()
        entries = [line for line in lines if line and not line.startswith("#")]
        package = r"https://conda[.]anaconda[.]org/[a-z0-9_-]+/(linux-64|noarch)/[^/#?]+#" + SHA
        if (len(entries) < 2 or entries[0] != "@EXPLICIT"
                or any(not re.fullmatch(package, line) for line in entries[1:])):
            raise ValueError(f"{env.name}: expected an explicit Linux lock with SHA-256 on every package")
        hashes = {}
        for url in entries[1:]:
            filename, digest = url.rsplit("/", 1)[1].split("#")
            hashes[filename] = digest
        locks[env.name] = lock, hashes
    if not locks:
        raise ValueError("At least one runtime environment is required")
    return locks


def image_inputs(tooling):
    definition = (CONTEXT / "Apptainer.def").read_text()
    bases = re.findall(r"^From:\s*(\S+)$", definition, re.M | re.I)
    if not bases or any(not re.fullmatch(r".+@sha256:" + SHA, base) for base in bases):
        raise ValueError("Each image base must include a SHA-256 digest")
    files = {}
    for path in sorted(CONTEXT.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"Image context contains a symlink: {path}")
        if path.is_file():
            files[path.relative_to(CONTEXT).as_posix()] = {
                "sha256": checksum(path), "mode": path.stat().st_mode & 0o777,
            }
    environment_locks()
    # The build runs inside this directory. Refuse external or ambiguous sources.
    allowed_sources = {"envs", *files}
    section = ""
    for line in definition.splitlines():
        if line.startswith("%"):
            section = line.strip()
        elif section.startswith("%files"):
            fields = shlex.split(line, comments=True)
            if fields and (section != "%files" or fields[0] not in allowed_sources):
                raise ValueError(f"Unfingerprinted %files source: {line}")
    return {"platform": "linux/amd64", "base": bases, "files": files,
            "arguments": BUILD_OPTIONS, "tools": tooling}


def build_tools():
    if (platform.system(), platform.machine()) != ("Linux", "x86_64"):
        raise ValueError("Building requires native x86-64 Linux")
    apptainer = Path(shutil.which("apptainer")).resolve()
    # The pinned DEB uses its bundled SquashFS binary ahead of the host PATH.
    buildcfg = subprocess.check_output([apptainer, "buildcfg"], text=True).splitlines()
    settings = dict(line.split("=", 1) for line in buildcfg if "=" in line)
    squashfs = Path(settings["LIBEXECDIR"]) / "apptainer/bin/mksquashfs"
    return {
        "apptainer": {
            "version": subprocess.check_output([apptainer, "--version"], text=True).strip(),
            "sha256": checksum(apptainer),
        },
        "mksquashfs": {
            "version": subprocess.check_output([squashfs, "-version"], text=True).splitlines()[0],
            "sha256": checksum(squashfs),
        },
    }


def fingerprint(inputs):
    return hashlib.sha256(json.dumps(inputs, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def resolve(tag):
    credentials = f"{os.environ['GITHUB_ACTOR']}:{os.environ['GH_TOKEN']}".encode()
    query = urlencode({"service": "ghcr.io", "scope": f"repository:{NAME}:pull"})
    token_request = Request(f"https://ghcr.io/token?{query}", headers={
        "Authorization": "Basic " + base64.b64encode(credentials).decode()})
    with urlopen(token_request, timeout=60) as response:
        token = json.load(response)["token"]
    request = Request(f"https://ghcr.io/v2/{NAME}/manifests/{tag}", headers={
        "Accept": "application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json",
        "Authorization": f"Bearer {token}"})
    try:
        with urlopen(request, timeout=60) as response:
            digest = response.headers["Docker-Content-Digest"]
            actual = "sha256:" + hashlib.sha256(response.read()).hexdigest()
    except HTTPError as error:
        if error.code == 404:
            errors = json.load(error).get("errors", [])
            if errors and all(row["code"] in {"MANIFEST_UNKNOWN", "NAME_UNKNOWN"} for row in errors):
                return None
        raise
    if digest != actual:
        raise ValueError("GHCR manifest does not match the advertised digest")
    return digest


def transfer(command, anonymous=False):
    env = os.environ.copy()
    # No credential file and no cache can satisfy the anonymous verification.
    with tempfile.TemporaryDirectory() as temp:
        if anonymous:
            env = {"PATH": env["PATH"], "HOME": temp, "APPTAINER_CONFIGDIR": temp,
                   "DOCKER_CONFIG": temp}
        else:
            env.update(APPTAINER_DOCKER_USERNAME=env["GITHUB_ACTOR"], APPTAINER_DOCKER_PASSWORD=env["GH_TOKEN"])
        subprocess.run(["apptainer", *command], env=env, check=True)


def pull(ref, path, expected=None, anonymous=False):
    if not re.fullmatch(re.escape(REGISTRY) + "@sha256:" + SHA, ref):
        raise ValueError(f"Expected immutable registry reference: {ref}")
    transfer(["pull", "--disable-cache", str(path), ref], anonymous)
    if expected and checksum(path) != expected:
        raise ValueError("Downloaded SIF differs from the tested bytes")
    test_image(path)


def test_image(path):
    definition = subprocess.check_output(["apptainer", "inspect", "--deffile", str(path)])
    if definition != (CONTEXT / "Apptainer.def").read_bytes():
        raise ValueError("SIF contains a different image definition")
    subprocess.run(["apptainer", "test", "--cleanenv", str(path)], check=True)
    command = ["apptainer", "exec", "--cleanenv", str(path)]
    for name, (lock, expected) in environment_locks().items():
        embedded = subprocess.check_output([*command, "cat", f"/opt/gwflow-envs/{name}/{lock.name}"])
        if embedded != lock.read_bytes():
            raise ValueError(f"{name}: SIF contains a different environment lock")
        # Read NUL-separated Conda records on the host. Tools-only prefixes need no Python.
        records = subprocess.check_output([
            *command, "sh", "-ec",
            r"""for file in "$1"/conda-meta/*.json; do cat "$file"; printf '\000'; done""",
            "sh", f"/opt/conda/envs/{name}",
        ])
        packages = (json.loads(row) for row in records.split(b"\0") if row)
        installed = {pkg["fn"]: pkg.get("sha256") for pkg in packages}
        if installed != expected:
            changed = sorted(key for key in installed.keys() | expected.keys()
                             if installed.get(key) != expected.get(key))
            raise ValueError(f"{name}: installed packages differ from the explicit lock: {changed}")


def verify(directory):
    saved = json.loads((directory / "candidate.json").read_text())
    inputs = image_inputs(saved["inputs"]["tools"])
    if (saved["inputs"] != inputs or saved["fingerprint"] != fingerprint(inputs)
            or saved["sif_sha256"] != checksum(directory / "runtime.sif")
            or saved["commit"] != os.environ["GITHUB_SHA"]):
        raise ValueError("Saved image identities differ from the tagged source or SIF")
    return saved


def prepare(directory, ci=False):
    image = directory / "runtime.sif"
    if (directory / "candidate.json").exists():
        verify(directory)
        test_image(image)
        return
    directory.mkdir(exist_ok=True, parents=True)
    inputs = image_inputs(build_tools())
    key = fingerprint(inputs)
    digest = None if ci else resolve("build-" + key)
    if digest:
        pull(f"{REGISTRY}@{digest}", image)
    else:
        subprocess.run(["sudo", "apptainer", "build", *BUILD_OPTIONS, str(image), "Apptainer.def"],
                       cwd=CONTEXT, check=True)
        test_image(image)
    saved = {"commit": os.environ["GITHUB_SHA"], "inputs": inputs, "fingerprint": key,
             "sif_sha256": checksum(image), "cache_digest": digest}
    (directory / "candidate.json").write_text(json.dumps(saved, indent=2) + "\n")


def publish(directory):
    saved = verify(directory)
    tag = "build-" + saved["fingerprint"]
    digest = resolve(tag)
    if saved["cache_digest"] and digest != saved["cache_digest"]:
        raise ValueError("The cached image fingerprint now resolves to a different manifest")
    if digest is None:
        transfer(["push", str(directory / "runtime.sif"), f"{REGISTRY}:{tag}"])
        digest = resolve(tag)
    ref = f"{REGISTRY}@{digest}"
    package = subprocess.check_output([
        "gh", "api", "orgs/MOMA-AUH/packages/container/gwflow-bwa-mem-dna-alignment"], text=True)
    visibility = json.loads(package)["visibility"]
    if visibility != "public":
        raise ValueError(f"Release images must be public. GHCR reports {visibility!r} for {NAME}.")
    with tempfile.TemporaryDirectory() as temp:
        pull(ref, Path(temp) / "anonymous.sif", saved["sif_sha256"], anonymous=True)
    with open(os.environ["GITHUB_OUTPUT"], "a") as out:
        print(f"image_ref={ref}\nsif_sha={saved['sif_sha256']}\nfingerprint={saved['fingerprint']}", file=out)


if __name__ == "__main__":
    action, path = sys.argv[1:]
    path = Path(path).resolve()
    if action in {"ci", "prepare"}:
        prepare(path, ci=action == "ci")
    elif action == "publish":
        publish(path)
    elif action == "pull":
        pull(os.environ["IMAGE_REF"], path, os.environ["SIF_SHA"], anonymous=True)
    else:
        sys.exit("Expected ci, prepare, publish, or pull")
