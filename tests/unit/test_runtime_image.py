"""Exercise SIF preparation offline at the GHCR and Apptainer boundaries."""

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import runtime_image as runtime


SIF = b"tested SIF"
LAYER = {"mediaType": "application/vnd.sylabs.sif.layer.v1.sif",
         "digest": "sha256:" + hashlib.sha256(SIF).hexdigest(), "size": len(SIF)}
MANIFEST = json.dumps({"schemaVersion": 2, "layers": [LAYER]}).encode()
DIGEST = "sha256:" + hashlib.sha256(MANIFEST).hexdigest()


def response(data=MANIFEST):
    stream = io.BytesIO(data)
    stream.status = 200
    stream.headers = {"Docker-Content-Digest": "sha256:" + hashlib.sha256(data).hexdigest(),
                      "Content-Type": "application/vnd.oci.image.manifest.v1+json"}
    return stream


def registry_error(status, *codes):
    body = json.dumps({"errors": [{"code": code} for code in codes]}).encode()
    return HTTPError("https://ghcr.io", status, "fixture", {}, io.BytesIO(body))


class RuntimeImageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.out = self.root / "image"
        self.context = self.root / "images/runtime"
        self.definition = self.context / "Apptainer.def"
        self.lock = self.context / "envs/tool/conda-linux-64.lock"
        self.lock.parent.mkdir(parents=True)
        self.definition.write_text("From: example@sha256:" + "a" * 64 + "\n")
        self.lock.with_name("environment.yml").write_text("name: tool\n")
        self.lock.write_text("@EXPLICIT\nhttps://conda.anaconda.org/conda-forge/linux-64/a.conda#" + "b" * 64 + "\n")
        self.enterContext(patch.dict(os.environ, {"PATH": os.environ["PATH"], "GITHUB_SHA": "1" * 40}, clear=True))
        self.enterContext(patch.object(runtime, "ROOT", self.root))
        self.enterContext(patch.object(runtime, "CONTEXT", self.context))
        self.enterContext(patch.object(runtime, "build_tools", return_value={"apptainer": "fixture"}))
        self.registry = self.enterContext(patch.object(runtime, "urlopen", return_value=response()))
        self.output = self.enterContext(patch.object(subprocess, "check_output", side_effect=self.inspect))
        self.commands = self.enterContext(patch.object(subprocess, "run", side_effect=self.run_command))
        self.log = self.enterContext(redirect_stdout(io.StringIO()))

    def inspect(self, command):
        if command[1] == "inspect":
            return self.definition.read_bytes()
        if command[-1] == "/opt/gwflow-envs/tool/conda-linux-64.lock":
            return self.lock.read_bytes()
        self.assertEqual(command[-1], "/opt/conda/envs/tool")
        return json.dumps({"fn": "a.conda", "sha256": "b" * 64}).encode() + b"\0"

    def run_command(self, command, *, check, **kwargs):
        self.assertTrue(check)
        if command[:2] == ["apptainer", "pull"]:
            Path(command[-2]).write_bytes(SIF)
        elif command[:3] == ["sudo", "apptainer", "build"]:
            Path(command[-2]).write_bytes(SIF)
        else:
            self.assertEqual(command[:3], ["apptainer", "test", "--cleanenv"])

    def test_ci_reuses_the_release_fingerprint_and_verifies_an_anonymous_digest_pull(self):
        runtime.prepare(self.out, ci=True)
        saved = runtime.verify(self.out)
        self.assertEqual(saved["cache_digest"], DIGEST)
        tag = "build-" + saved["fingerprint"]
        lookup = self.registry.call_args.args[0]
        name = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["name"]
        self.assertEqual(lookup.full_url, f"https://ghcr.io/v2/moma-auh/{name}/manifests/{tag}")
        self.assertEqual(lookup.get_header("Authorization"), "Bearer QQ==")
        pull, test = self.commands.call_args_list
        image = str(self.out / "runtime.sif")
        self.assertEqual(pull.args[0], ["apptainer", "pull", "--disable-cache", image, runtime.REGISTRY + "@" + DIGEST])
        self.assertEqual(set(pull.kwargs["env"]), {"PATH", "HOME", "APPTAINER_CONFIGDIR", "DOCKER_CONFIG"})
        self.assertEqual(test.args[0], ["apptainer", "test", "--cleanenv", image])
        self.assertIn("Reused", self.log.getvalue())
        self.assertIn(DIGEST, self.log.getvalue())

        self.registry.side_effect = [response(b'{"token":"release"}'), response()]
        with patch.dict(os.environ, GITHUB_ACTOR="runner", GH_TOKEN="fixture"):
            runtime.prepare(self.root / "release")
        self.assertEqual(self.registry.call_args.args[0].full_url, lookup.full_url)
        self.assertEqual(self.registry.call_args.args[0].get_header("Authorization"), "Bearer release")

    def test_build_and_verify_only_on_missing_tag_or_first_push(self):
        for code in ("MANIFEST_UNKNOWN", "NAME_UNKNOWN"):
            with self.subTest(code=code):
                self.registry.side_effect = registry_error(404, code)
                self.commands.reset_mock()
                directory = self.root / code
                runtime.prepare(directory, ci=True)
                self.assertIsNone(runtime.verify(directory)["cache_digest"])
                build, test = self.commands.call_args_list
                self.assertEqual(build.args[0][:3], ["sudo", "apptainer", "build"])
                self.assertEqual(test.args[0][1], "test")
                self.assertIn(code, self.log.getvalue())
                self.assertIn("Built", self.log.getvalue())

    def test_only_image_changes_require_a_new_build(self):
        def qualify(name):
            runtime.prepare(self.root / name, ci=True)
            return runtime.verify(self.root / name)["fingerprint"]

        def manifest(request, timeout):
            if request.full_url.endswith("/build-" + published):
                return response()
            raise registry_error(404, "MANIFEST_UNKNOWN")

        published = qualify("original")
        self.registry.side_effect = manifest
        (self.root / "pyproject.toml").write_text('[project]\nversion = "9.9.9"\n')
        (self.root / "src").mkdir()
        (self.root / "src/task.py").write_text("# new task\n")
        os.environ["GITHUB_SHA"] = "2" * 40
        self.assertEqual(qualify("source"), published)
        definition = self.definition.read_bytes()
        self.definition.write_bytes(definition + b"%test\n    true\n")
        self.assertNotEqual(qualify("recipe"), published)
        self.definition.write_bytes(definition)
        self.lock.write_bytes(self.lock.read_bytes() + b"# changed\n")
        self.assertNotEqual(qualify("lock"), published)
        operations = [call.args[0][1] if call.args[0][0] == "apptainer" else call.args[0][2]
                      for call in self.commands.call_args_list]
        self.assertEqual(operations, ["pull", "test", "pull", "test", "build", "test", "build", "test"])

    def test_registry_failures_never_build(self):
        partial = response()
        partial.status = 206
        for failure in (URLError("offline"), TimeoutError(), registry_error(401, "UNAUTHORIZED"),
                        registry_error(403, "DENIED"), registry_error(429, "TOOMANYREQUESTS"),
                        registry_error(500, "MANIFEST_UNKNOWN"), registry_error(404),
                        registry_error(404, "MANIFEST_UNKNOWN", "DENIED"),
                        HTTPError("https://ghcr.io", 404, "", {}, io.BytesIO(b"missing")), partial):
            with self.subTest(failure=failure):
                self.registry.side_effect = [failure]
                with self.assertRaises((URLError, TimeoutError, ValueError)):
                    runtime.prepare(self.out, ci=True)
                self.commands.assert_not_called()
                self.assertFalse((self.out / "candidate.json").exists())

    def test_release_token_errors_are_not_manifest_misses(self):
        for failure in (registry_error(404, "NAME_UNKNOWN"), registry_error(403, "DENIED"),
                        response(b'{"token": ""}')):
            with self.subTest(failure=failure), patch.dict(os.environ, GITHUB_ACTOR="runner", GH_TOKEN="test"):
                self.registry.side_effect = [failure]
                with self.assertRaises((HTTPError, ValueError)):
                    runtime.prepare(self.out)
                self.commands.assert_not_called()

    def test_bad_manifest_or_sif_fails_without_rebuilding(self):
        mismatch = response()
        mismatch.headers["Docker-Content-Digest"] = "sha256:" + "f" * 64
        wrong_type = response()
        wrong_type.headers["Content-Type"] = "text/html"
        for result in (mismatch, wrong_type, response(b"{}"), response(b"not-json"),
                       response(json.dumps({"schemaVersion": 2, "layers": [LAYER, LAYER]}).encode()),
                       response(MANIFEST.replace(b".sif", b".tar")),
                       response(MANIFEST.replace(LAYER["digest"].encode(), b"sha256:invalid")),
                       response(MANIFEST.replace(LAYER["digest"].encode(), b"sha256:" + b"c" * 64)),
                       response(json.dumps({"schemaVersion": 2, "layers": [dict(LAYER, size=99)]}).encode())):
            with self.subTest(manifest=result.getvalue()):
                self.registry.return_value = result
                self.commands.reset_mock()
                with self.assertRaises(ValueError):
                    runtime.prepare(self.out, ci=True)
                for call in self.commands.call_args_list:
                    self.assertEqual(call.args[0][:2], ["apptainer", "pull"])
                self.assertFalse((self.out / "candidate.json").exists())

    def test_failed_pull_or_image_checks_cannot_fall_back_to_a_build(self):
        self.commands.side_effect = subprocess.CalledProcessError(1, ["apptainer", "pull"])
        with self.assertRaises(subprocess.CalledProcessError):
            runtime.prepare(self.out, ci=True)
        self.commands.assert_called_once()
        self.assertFalse((self.out / "candidate.json").exists())

        self.commands.side_effect = self.run_command
        definition = self.definition.read_bytes()
        for outputs, error in (([b"wrong"], "definition"),
                               ([definition, b"wrong"], "environment lock"),
                               ([definition, self.lock.read_bytes(), b""], "installed packages")):
            with self.subTest(error=error):
                self.registry.return_value = response()
                self.output.side_effect = outputs
                self.commands.reset_mock()
                with self.assertRaisesRegex(ValueError, error):
                    runtime.prepare(self.out, ci=True)
                self.assertTrue(all(call.args[0][0] == "apptainer" for call in self.commands.call_args_list))
                self.assertFalse((self.out / "candidate.json").exists())

    def test_publication_refuses_a_moved_or_disappeared_fingerprint(self):
        with patch.dict(os.environ, GITHUB_ACTOR="runner", GH_TOKEN="fixture"):
            self.registry.side_effect = [response(b'{"token":"release"}'), response()]
            runtime.prepare(self.out)
            self.commands.reset_mock()
            for result in (response(MANIFEST + b"\n"), registry_error(404, "MANIFEST_UNKNOWN")):
                with self.subTest(result=result):
                    self.registry.side_effect = [response(b'{"token":"release"}'), result]
                    with self.assertRaisesRegex(ValueError, "different manifest"):
                        runtime.publish(self.out)
                    self.commands.assert_not_called()
