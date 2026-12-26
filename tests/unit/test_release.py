"""Offline regression tests for fingerprints, conflict handling and build inputs."""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import runtime_image
import release


class ReleaseVersionTests(unittest.TestCase):
    def test_change_advice_preserves_prerelease_and_is_nonblocking(self):
        for change, requested, suggested in (
            ("maintenance", "v0.8.0", "v0.7.3"),
            ("new-tool", "v0.7.3rc1", "v0.8.0rc1"),
            ("tool-upgrade", "v0.7.3", "v0.8.0"),
            ("major", "v0.8.0", "v1.0.0"),
        ):
            with self.subTest(change=change), patch.object(
                release, "api", return_value={"tag_name": "v0.7.2"}
            ), patch("sys.stderr", new_callable=io.StringIO) as errors:
                release.check_next_release(requested, change=change)
                self.assertIn("Warning", errors.getvalue())
                self.assertIn(requested, errors.getvalue())
                self.assertIn(suggested, errors.getvalue())

    def test_change_advice_keeps_the_consecutive_guard(self):
        with patch.object(release, "api", return_value={"tag_name": "v0.7.2"}), \
             patch("sys.stderr", new_callable=io.StringIO) as errors:
            release.check_next_release("v0.8.0")
            release.check_next_release("v0.7.3", change="maintenance")
            release.check_next_release("v0.8.0", change="new-tool")
            with self.assertRaises(ValueError):
                release.check_next_release("v0.9.0", change="new-tool")
            self.assertEqual(errors.getvalue(), "")

    def test_accepts_one_increment_and_resets_lower_components(self):
        for latest, requested in (
            ("v1.2.3", "v1.2.4"), ("v1.2.3", "v1.3.0"), ("v1.2.3", "v2.0.0"),
            ("v0.12.9", "v0.12.10"), ("v0.12.9", "v1.0.0"),
        ):
            with self.subTest(latest=latest, requested=requested):
                release.check_release_version(latest, requested)

    def test_rejects_skips_downgrades_and_malformed_tags(self):
        for requested in (
            "v1.3.1", "v1.4.0", "v1.2.2", "v.1.2.2", "v1.2.3", "v1.2.5",
            "v2.1.0", "v2.0.1", "v3.0.0", "v01.3.0", "v1.03.0", "v1.2.04",
            "v1.2.4.0", "v1.2.4x", "1.3.0", "v1.2.4rc01", "v1.2.4.dev02",
            "v1.2.4.post1", "v1.2.4+local", "v1.2.4-rc1",
        ):
            with self.subTest(requested=requested), self.assertRaises(ValueError):
                release.check_release_version("v1.2.3", requested)

    def test_prereleases_must_target_an_allowed_version(self):
        for requested in ("v1.2.4.dev1", "v1.3.0rc1", "v2.0.0b2", "v2.0.0a1.dev2"):
            with self.subTest(requested=requested):
                release.check_release_version("v1.2.3", requested)
        with self.assertRaises(ValueError):
            release.check_release_version("v1.2.3", "v1.3.1rc1")

    def test_requires_a_canonical_final_baseline(self):
        for latest in ("", "v1.02.3", "v1.2.3rc1"):
            with self.subTest(latest=latest), self.assertRaises(ValueError):
                release.check_release_version(latest, "v1.2.4")

    def test_first_release_requires_a_canonical_tag_and_no_published_final(self):
        def no_final(path, missing=False):
            if path == "releases/latest":
                return None
            self.assertEqual(path, "releases?page=1&per_page=100")
            return [{"draft": True, "prerelease": False}, {"draft": False, "prerelease": True}]

        with patch.object(release, "api", side_effect=no_final):
            release.check_next_release("v0.1.0")
            with self.assertRaises(ValueError):
                release.check_next_release("v0.01.0")
        with patch.object(release, "api", side_effect=[None, [{"draft": False, "prerelease": False}]]):
            with self.assertRaisesRegex(ValueError, "latest"):
                release.check_next_release("v0.1.0")

    def test_only_version_changes_need_a_release_lookup_in_pr_ci(self):
        base = '[project]\nversion = "0.1.2"\n'
        with (patch.object(subprocess, "check_output", return_value=base),
              patch.object(release, "api", return_value={"tag_name": "v0.1.2"}) as lookup):
            with patch.object(release, "project_version", return_value="0.1.2"):
                release.check_version_change()
                lookup.assert_not_called()
            with patch.object(release, "project_version", return_value="0.1.3"):
                release.check_version_change()
            with patch.object(release, "project_version", return_value="0.1.4"), self.assertRaises(ValueError):
                release.check_version_change()

    def test_lookup_errors_do_not_allow_a_release(self):
        with patch.object(release, "api", side_effect=URLError("offline")):
            with self.assertRaises(URLError):
                release.check_next_release("v0.1.0")


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        env = patch.dict(os.environ, {
            "IMAGE_REF": runtime_image.REGISTRY + "@sha256:" + "1" * 64, "SIF_SHA": "2" * 64,
            "FINGERPRINT": "3" * 64, "GITHUB_SHA": "4" * 40, "GITHUB_REF_NAME": "v" + release.project_version(),
            "GITHUB_ACTOR": "runner", "GH_TOKEN": "fixture",
        })
        env.start()
        self.addCleanup(env.stop)

    def test_guard_requires_successful_gwflow_ci_on_the_tagged_commit(self):
        source = os.environ["GITHUB_SHA"]
        repo = f"{release.ORG}/{release.PACKAGE}"
        output = self.work / "outputs"
        env = dict(DEFAULT_BRANCH="master", GITHUB_REPOSITORY=repo, PROTECTED="true",
                   GITHUB_REF="refs/tags/" + os.environ["GITHUB_REF_NAME"], GITHUB_OUTPUT=str(output))
        run = dict(id=19, run_attempt=1, head_sha=source, head_branch="master", event="push",
                   conclusion="success", head_repository={"full_name": repo})
        with (patch.dict(os.environ, env), patch.object(release, "check_next_release"),
              patch.object(subprocess, "check_output", return_value=source), patch.object(subprocess, "run")):
            for name, result in (("mapping-ci", "success"), ("gwflow-ci", "failure"), ("gwflow-ci", "skipped")):
                with (self.subTest(name=name, result=result),
                      patch.object(release, "pages", side_effect=[[run], [{"name": name, "conclusion": result}]]),
                      self.assertRaisesRegex(ValueError, "gwflow-ci")):
                    release.guard()
            self.assertFalse(output.exists())
            with patch.object(release, "pages", side_effect=[[run], [{"name": "gwflow-ci", "conclusion": "success"}]]):
                release.guard()
            self.assertEqual(output.read_text(), "ci=19\n")

    def test_guard_rejects_skipped_versions_before_publication(self):
        env = dict(DEFAULT_BRANCH="master", GITHUB_REPOSITORY=f"{release.ORG}/{release.PACKAGE}",
                   GITHUB_REF_NAME="v0.1.4", GITHUB_REF="refs/tags/v0.1.4", PROTECTED="true")
        with (patch.dict(os.environ, env), patch.object(release, "project_version", return_value="0.1.4"),
              patch.object(release, "api", return_value={"tag_name": "v0.1.2"}),
              self.assertRaisesRegex(ValueError, "v0.1.3, v0.2.0, v1.0.0")):
            release.guard()

    def test_reuse_requires_successful_pr_evidence_for_the_merged_tree(self):
        source, head, tree = "4" * 40, "5" * 40, "6" * 40
        pr = {"number": 7, "merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": source,
              "base": {"ref": "master"}, "head": {"sha": head, "repo": {"id": 9}}}
        run = {"id": 21, "run_attempt": 2, "head_sha": head, "head_repository": {"id": 9},
               "event": "pull_request", "conclusion": "success"}
        evidence = f"installed-package-evidence-7-{tree}-2"

        for overrides, artifact, expected in (
            ({}, {"name": evidence, "expired": False}, 21),
            ({}, {"name": evidence.replace(tree, "8" * 40), "expired": False}, None),
            ({}, {"name": evidence.removesuffix("2") + "1", "expired": False}, None),
            ({}, {"name": evidence, "expired": True}, None),
            ({"conclusion": "failure"}, {"name": evidence, "expired": False}, None),
            ({"head_repository": {"id": 10}}, {"name": evidence, "expired": False}, None),
        ):
            with self.subTest(overrides=overrides, artifact=artifact):
                responses = {
                    f"commits/{source}/pulls?page=1&per_page=100": [pr],
                    f"actions/workflows/ci.yml/runs?event=pull_request&status=success&head_sha={head}&page=1&per_page=100":
                        {"workflow_runs": [dict(run, **overrides)]},
                    f"actions/runs/21/artifacts?name={evidence}&page=1&per_page=100": {"artifacts": [artifact]},
                }
                with patch.object(release, "api", side_effect=responses.__getitem__):
                    self.assertEqual(release.matching_pr_ci(source, "master", tree), expected)

    def test_pr_lookup_failure_leaves_full_qualification_enabled(self):
        output = self.work / "output"
        output.touch()
        with patch.dict(os.environ, {"GITHUB_OUTPUT": str(output), "GITHUB_REF_NAME": "master", "SOURCE_TREE": "6" * 40}):
            with patch.object(release, "api", side_effect=URLError("fixture")), redirect_stdout(io.StringIO()):
                release.reuse_pr_ci()
        self.assertEqual(output.read_text(), "")

    def test_build_uses_working_tree_and_injects_only_the_copy(self):
        fake = self.work / "conda"
        fake.write_text("""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
assert args[0] == "build" and "--no-anaconda-upload" in args
assert "pkg_format: 2" in Path(os.environ["CONDARC"]).read_text()
directory = Path(args[args.index("--output-folder") + 1], "noarch")
source = Path(args[-1]).parent
assert list(source.glob("src/gwflow_bwa_mem_alignment/*.py"))
manifest = source / "src/gwflow_bwa_mem_alignment/image-manifest.json"
assert json.loads(manifest.read_text()) == {"runtime": {
    "registry_ref": os.environ["IMAGE_REF"], "sif_sha256": os.environ["SIF_SHA"]}}
directory.mkdir(parents=True)
(directory / "test.conda").write_bytes(b"synthetic build")
""")
        fake.chmod(0o755)
        env = dict(os.environ, PATH=f"{self.work}:{os.environ['PATH']}")
        subprocess.run(["bash", ROOT / "scripts/build-package.sh", self.work / "out"], check=True, env=env)
        self.assertEqual((self.work / "out/test.conda").read_bytes(), b"synthetic build")
        self.assertEqual(json.loads((ROOT / "src/gwflow_bwa_mem_alignment/image-manifest.json").read_text()), {})

    def test_fingerprint_covers_image_files_tools_and_arguments(self):
        context = self.work / "context"
        shutil.copytree(runtime_image.CONTEXT, context)
        with patch.object(runtime_image, "CONTEXT", context):
            def key(version="A"):
                return runtime_image.fingerprint(runtime_image.image_inputs({"tool": version}))
            first = key()
            self.assertNotEqual(first, key("B"))
            with patch.object(runtime_image, "BUILD_OPTIONS", ["--arch", "amd64", "--reproducible"]):
                self.assertNotEqual(first, key())
            (self.work / "pyproject.toml").write_text("version = '9.9.9'")
            self.assertEqual(first, key())
            envs = context / "envs"
            source = next(envs.iterdir())
            second = Path(tempfile.mkdtemp(prefix="test-", dir=envs))
            shutil.copytree(source, second, dirs_exist_ok=True)
            with_two = key()
            self.assertNotEqual(first, with_two)
            lock = second / "conda-linux-64.lock"
            lock.write_bytes(lock.read_bytes() + b"# change\n")
            self.assertNotEqual(with_two, key())
            valid = lock.read_bytes()
            lock.write_bytes(valid.replace(b".conda#", b".conda#BAD", 1))
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                key()
            lock.unlink()
            with self.assertRaisesRegex(ValueError, "conda-linux-64.lock"):
                key()
            lock.write_bytes(valid)
            definition = context / "Apptainer.def"
            definition.write_text(definition.read_text() + "\n%files\n  ../pyproject.toml /opt/out\n")
            with self.assertRaisesRegex(ValueError, "Unfingerprinted"):
                key()

    def test_second_environment_must_match_its_own_installed_packages(self):
        context = self.work / "context"
        context.mkdir()
        (context / "Apptainer.def").write_bytes(b"fixture")
        for name, version in (("current", "2"), ("legacy", "1")):
            env = context / "envs" / name
            env.mkdir(parents=True)
            (env / "environment.yml").write_text(f"name: {name}\n")
            (env / "conda-linux-64.lock").write_text(
                f"@EXPLICIT\nhttps://conda.anaconda.org/conda-forge/linux-64/tool-{version}.conda#{version * 64}\n"
            )

        def output(command):
            if command[1] == "inspect":
                return b"fixture"
            if "cat" in command:
                return (context / command[-1].replace("/opt/gwflow-envs/", "envs/")).read_bytes()
            # Both prefixes contain version 2, despite the separate embedded locks.
            return json.dumps({"fn": "tool-2.conda", "sha256": "2" * 64}).encode() + b"\0"

        with (patch.object(runtime_image, "CONTEXT", context),
              patch.object(subprocess, "check_output", side_effect=output),
              patch.object(subprocess, "run"),
              self.assertRaisesRegex(ValueError, "legacy")):
            runtime_image.test_image(self.work / "runtime.sif")

    def test_only_confirmed_missing_manifest_permits_a_build(self):
        for status, code in [(404, "MANIFEST_UNKNOWN"), (404, "NAME_UNKNOWN"), (404, "DENIED"),
                             (401, "UNAUTHORIZED"), (403, "DENIED"), (429, "TOOMANYREQUESTS"), (500, "UNKNOWN")]:
            with self.subTest(status=status, code=code):
                token = io.BytesIO(b'{"token":"fixture"}')
                token.status = 200
                error = HTTPError("https://registry.invalid", status, "", {},
                                  io.BytesIO(json.dumps({"errors": [{"code": code}]}).encode()))
                with patch.object(runtime_image, "urlopen", side_effect=[token, error]), redirect_stdout(io.StringIO()):
                    if code in {"MANIFEST_UNKNOWN", "NAME_UNKNOWN"}:
                        self.assertIsNone(runtime_image.resolve("build-test"))
                    else:
                        with self.assertRaises(HTTPError):
                            runtime_image.resolve("build-test")

    def test_image_publication_requires_public_visibility_and_a_verified_anonymous_pull(self):
        digest = "sha256:" + "1" * 64
        ref = f"{runtime_image.REGISTRY}@{digest}"
        saved = {"fingerprint": "3" * 64, "cache_digest": digest, "sif_sha256": "2" * 64}
        output = self.work / "outputs"
        with (
            patch.object(runtime_image, "verify", return_value=saved),
            patch.object(runtime_image, "resolve", return_value=runtime_image.Manifest(digest, "2" * 64, 10)),
            patch.object(subprocess, "check_output") as package,
            patch.object(runtime_image, "pull") as pull,
            patch.dict(os.environ, GITHUB_OUTPUT=str(output)),
        ):
            for visibility in ("private", "internal"):
                package.return_value = json.dumps({"visibility": visibility})
                with self.subTest(visibility=visibility), self.assertRaisesRegex(ValueError, "must be public"):
                    runtime_image.publish(self.work)
                self.assertFalse(output.exists())
            pull.assert_not_called()
            package.return_value = '{"visibility":"public"}'
            pull.side_effect = ValueError("SIF checksum mismatch")
            with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                runtime_image.publish(self.work)
            self.assertFalse(output.exists())
            pull.reset_mock(side_effect=True)
            runtime_image.publish(self.work)
            pull.assert_called_once_with(ref, unittest.mock.ANY, saved["sif_sha256"], anonymous=True, size=10)
            self.assertIn(f"image_ref={ref}", output.read_text().splitlines())

    def test_saved_package_is_bound_to_commit_image_and_tested_bytes(self):
        path = self.work / f"{release.PACKAGE}-{release.project_version()}-py_0.conda"
        path.write_bytes(b"synthetic")
        expected = release.metadata(self.work, save=True)
        self.assertEqual(expected, release.metadata(self.work))
        with patch.dict(os.environ, {"SIF_SHA": "5" * 64}):
            with self.assertRaisesRegex(ValueError, "differ"):
                release.metadata(self.work)
        path.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "differ"):
            release.metadata(self.work)

    def test_published_notes_lead_with_current_summary_and_preserve_build_identity(self):
        version = release.project_version()
        package = self.work / f"{release.PACKAGE}-{version}-py_0.conda"
        package.write_bytes(b"fixture")
        data = release.metadata(self.work, save=True)
        summary = (ROOT / "docs" / "releases" / f"v{version}.md").read_text().strip()
        with patch.dict(os.environ, GITHUB_REPOSITORY="owner/repo", SOURCE_CI="11", GITHUB_RUN_ID="22"):
            with patch.object(release, "api", return_value=None), patch.object(subprocess, "run") as create:
                release.publish_notes(self.work)
                notes = create.call_args.kwargs["input"]
            visible, details = notes.split("<details>")
            self.assertTrue(summary and visible.startswith(summary + "\n"))
            self.assertIn(f"{release.PACKAGE}={version}=py_0", visible)
            self.assertIn(f"gwflow=={release.MIN_GWFLOW}", visible)
            self.assertIn(f"/tree/v{version}/example", visible)
            for key in ("filename", "conda_sha256", "source", "image_ref", "sif_sha256", "fingerprint"):
                self.assertIn(data[key], details)
            for run in ("11", "22"):
                self.assertIn(f"/actions/runs/{run}", details)
            prerelease = not version.replace(".", "").isdigit()
            self.assertEqual("--prerelease" in create.call_args.args[0], prerelease)
            existing = dict(tag_name=data["tag"], name=data["tag"], target_commitish=data["source"],
                            draft=False, prerelease=prerelease, body=notes)
            with patch.object(release, "api", return_value=existing), patch.object(subprocess, "run") as create:
                release.publish_notes(self.work)
                create.assert_not_called()

    def test_prerelease_does_not_replace_the_latest_final_release(self):
        tag = "v1.2.3rc1.dev2"
        with (patch.object(release, "metadata", return_value={"tag": tag, "source": "a" * 40}),
              patch.dict(os.environ, GITHUB_REPOSITORY="owner/repo", SOURCE_CI="11", GITHUB_RUN_ID="22"),
              patch.object(release, "render_notes", return_value="preview"),
              patch.object(release, "api", return_value=None) as lookup,
              patch.object(subprocess, "run") as create):
            release.publish_notes(self.work)
            self.assertIn("--prerelease", create.call_args.args[0])
            lookup.return_value = dict(tag_name=tag, name=tag, target_commitish="a" * 40,
                                       draft=False, prerelease=False, body="preview")
            with self.assertRaisesRegex(ValueError, "Conflict"):
                release.publish_notes(self.work)

    def test_missing_or_blank_summary_names_the_file_to_write(self):
        with patch.object(release, "ROOT", self.work):
            path = self.work / "docs/releases/v9.0.0.md"
            path.parent.mkdir(parents=True)
            for content in (None, "  \n"):
                if content is not None:
                    path.write_text(content)
                with self.assertRaisesRegex(ValueError, "docs/releases/v9.0.0.md"):
                    release.release_summary("v9.0.0")

    def test_channel_versions_exclude_prereleases_and_deduplicate_floor(self):
        def selected(versions):
            data = {"files": [{"version": v, "basename": "noarch/gwflow-" + v, "labels": ["main"]}
                              for v in versions]}
            with patch.object(release, "urlopen", return_value=io.BytesIO(json.dumps(data).encode())):
                with redirect_stdout(io.StringIO()) as output:
                    release.versions()
                return output.getvalue().splitlines()
        self.assertEqual(selected(["1.2.0", "1.2.1", "1.3.0rc1", "2.0.0"]), ["1.2.1"])
        self.assertEqual(selected(["1.2.1", "1.10.0", "1.9.0", "1.12.0.dev1"]), ["1.2.1", "1.10.0"])
