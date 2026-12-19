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
from typing import NamedTuple
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
CONTEXT = ROOT / "images/runtime"
NAME = "moma-auh/gwflow-bwa-mem-alignment"
REGISTRY = f"oras://ghcr.io/{NAME}"
MANIFEST_TYPES = ("application/vnd.oci.image.manifest.v1+json",
                  "application/vnd.docker.distribution.manifest.v2+json")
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


class NoRedirect(HTTPRedirectHandler):
    # A redirected 404 is not a GHCR miss. Keep credentials on ghcr.io.
    def redirect_request(self, *args):
        return None


urlopen = build_opener(NoRedirect).open


def release_token():
    credentials = f"{os.environ['GITHUB_ACTOR']}:{os.environ['GH_TOKEN']}".encode()
    query = urlencode({"service": "ghcr.io", "scope": f"repository:{NAME}:pull"})
    token_request = Request(f"https://ghcr.io/token?{query}", headers={
        "Authorization": "Basic " + base64.b64encode(credentials).decode()})
    with urlopen(token_request, timeout=60) as response:
        if response.status != 200:
            raise ValueError(f"Unexpected GHCR token status {response.status}")
        data = json.load(response)
    token = data.get("token") if isinstance(data, dict) else None
    if not isinstance(token, str) or not token.strip():
        raise ValueError("GHCR did not issue a pull token")
    return token


class Manifest(NamedTuple):
    digest: str
    sif_sha256: str
    size: int


def resolve(tag, *, anonymous=False):
    # GHCR can deny scoped anonymous token requests before the first push.
    # Use GHCR's public bearer (base64 of "A", also used by Homebrew) to
    # query the manifest directly. A denial is never a cache miss.
    token = "QQ==" if anonymous else release_token()
    request = Request(f"https://ghcr.io/v2/{NAME}/manifests/{tag}", headers={
        "Accept": ", ".join(MANIFEST_TYPES),
        "Authorization": f"Bearer {token}"})
    try:
        with urlopen(request, timeout=60) as response:
            if response.status != 200:
                raise ValueError(f"Unexpected GHCR manifest status {response.status}")
            media_type = response.headers.get("Content-Type", "").partition(";")[0].strip()
            if media_type not in MANIFEST_TYPES:
                raise ValueError(f"Unexpected GHCR manifest content type {media_type!r}")
            digest = response.headers.get("Docker-Content-Digest")
            body = response.read()
    except HTTPError as error:
        if error.code != 404:
            raise
        try:
            data = json.load(error)
        except ValueError as exc:
            raise ValueError("Unexpected non-JSON GHCR 404 response") from exc
        errors = data.get("errors") if isinstance(data, dict) else None
        if not (isinstance(errors, list) and errors
                and all(isinstance(row, dict) and row.get("code") in ("MANIFEST_UNKNOWN", "NAME_UNKNOWN")
                        for row in errors)):
            error.add_note("GHCR did not confirm a missing manifest or repository")
            raise
        code = errors[0]["code"]
        reason = "no image repository yet" if code == "NAME_UNKNOWN" else "no matching manifest"
        print(f"GHCR returned {code} for {NAME}:{tag} ({reason})", flush=True)
        return None
    if digest != "sha256:" + hashlib.sha256(body).hexdigest():
        raise ValueError("GHCR manifest does not match the advertised digest")
    # Apptainer publishes the SIF itself as the sole ORAS layer.
    match json.loads(body):
        case {"schemaVersion": 2, "layers": [{"mediaType": "application/vnd.sylabs.sif.layer.v1.sif",
                                            "digest": str() as layer, "size": size}]}:
            if type(size) is int and size > 0 and re.fullmatch("sha256:" + SHA, layer):
                return Manifest(digest, layer.removeprefix("sha256:"), size)
    raise ValueError("Expected a GHCR manifest with one SHA-256 SIF layer")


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


def pull(ref, path, expected, anonymous=False, *, size=None):
    if not re.fullmatch(re.escape(REGISTRY) + "@sha256:" + SHA, ref):
        raise ValueError(f"Expected immutable registry reference: {ref}")
    transfer(["pull", "--disable-cache", str(path), ref], anonymous)
    if size is not None and path.stat().st_size != size:
        raise ValueError("Downloaded SIF size differs from the GHCR manifest")
    if checksum(path) != expected:
        raise ValueError("Downloaded SIF has a different SHA-256 checksum")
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
    if not ci and (directory / "candidate.json").exists():
        saved = verify(directory)
        test_image(image)
        print(f"Reused verified release candidate for build-{saved['fingerprint']}")
        return
    directory.mkdir(exist_ok=True, parents=True)
    inputs = image_inputs(build_tools())
    key = fingerprint(inputs)
    tag = "build-" + key
    print(f"Looking up {REGISTRY}:{tag}", flush=True)
    manifest = resolve(tag, anonymous=ci)
    if manifest is not None:
        ref = f"{REGISTRY}@{manifest.digest}"
        pull(ref, image, manifest.sif_sha256, anonymous=ci, size=manifest.size)
        print(f"Reused verified SIF {ref} matching {tag}")
    else:
        subprocess.run(["sudo", "apptainer", "build", *BUILD_OPTIONS, str(image), "Apptainer.def"],
                       cwd=CONTEXT, check=True)
        test_image(image)
        print(f"Built and verified local SIF for missing {tag}")
    saved = {"commit": os.environ["GITHUB_SHA"], "inputs": inputs, "fingerprint": key,
             "sif_sha256": manifest.sif_sha256 if manifest else checksum(image),
             "cache_digest": manifest.digest if manifest else None}
    (directory / "candidate.json").write_text(json.dumps(saved, indent=2) + "\n")


def publish(directory):
    saved = verify(directory)
    tag = "build-" + saved["fingerprint"]
    manifest = resolve(tag)
    if saved["cache_digest"] and (manifest is None or manifest.digest != saved["cache_digest"]):
        raise ValueError("The cached image fingerprint now resolves to a different manifest")
    if manifest is None:
        transfer(["push", str(directory / "runtime.sif"), f"{REGISTRY}:{tag}"])
        manifest = resolve(tag)
    if manifest is None or manifest.sif_sha256 != saved["sif_sha256"]:
        raise ValueError("GHCR fingerprint does not identify the tested SIF")
    ref = f"{REGISTRY}@{manifest.digest}"
    package = subprocess.check_output([
        "gh", "api", "orgs/MOMA-AUH/packages/container/gwflow-bwa-mem-alignment"], text=True)
    visibility = json.loads(package)["visibility"]
    if visibility != "public":
        raise ValueError(f"Release images must be public. GHCR reports {visibility!r} for {NAME}.")
    with tempfile.TemporaryDirectory() as temp:
        pull(ref, Path(temp) / "anonymous.sif", saved["sif_sha256"], anonymous=True, size=manifest.size)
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
