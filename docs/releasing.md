# Qualify and publish a mapping release

The version in `pyproject.toml` sets the package version and its matching release tag. The release workflow starts when GitHub receives that protected tag.

## Prepare access

Enable Actions for the repository. Keep the default workflow token read-only. Protect the default branch and require the GitHub Actions check named `gwflow-ci`. Apply the update and deletion rules to `v*` tags. Grant tag creation only to authorized maintainers through the organization's release process.

Give GitHub Actions in this repository access to the GHCR package `gwflow-bwa-mem-alignment` in the MOMA-AUH organization. The image upload job requests `packages: write`. The release image lookup job requests `packages: read`. Keep the `build-<fingerprint>` tags and their manifests while any supported Conda build references their digests. MOMA-AUH allows public packages. Verify visibility on the first push. If GitHub reports a private package, review its contents before changing visibility to **Public** in the package settings. The change applies to all versions and cannot be reversed. Rerun the failed jobs after confirming anonymous access.

Configure the GitHub environment `anaconda-release` to allow deployments only from tags matching `v*`. Store `ANACONDA_API_TOKEN` as a GitHub Actions repository secret. Give the token upload access for the mapping package in the MOMA-AUH Anaconda.org channel. The Conda upload job uses the environment and reads the repository secret. The release notes job requests `contents: write`.

The hosted Ubuntu jobs install native x86-64 Apptainer. They need access to GitHub, GHCR, Docker Hub, and the Conda channels. They use synthetic reads and references. Each worker process uses a SIF file staged on its host.

## Choose the version component

Use the change since the last published final release to choose which
component of `vX.Y.Z` to increment. If several descriptions apply, use
the highest applicable component.

| Change | Increment | `--change` |
| --- | --- | --- |
| First stable release or major redesign | X | `major` |
| Add a distinct analysis tool to a composite workflow | Y | `new-tool` |
| Upgrade the analysis application wrapped by a standalone package | Y | `tool-upgrade` |
| Change an existing tool's use, parameters, tasks, retained outputs, dependency pins, or bug fixes | Z | `maintenance` |

For example, adding LINX to a workflow advances `v0.6.1` to `v0.7.0`.
Adding a germline task for the same LINX application advances `v0.7.0`
to `v0.7.1`. Upgrading the underlying LINX application increments Y
in the standalone wrapper. Updating the workflow's wrapper pin increments Z.

Include the change type in the preflight to get a warning and a suggested
tag when the proposed component differs. The check relies on your
classification. A warning leaves the requested tag unchanged. The existing
consecutive-version guard still rejects invalid jumps. For a first release
there is no previous component to compare.

```bash
python3 scripts/release.py check-version "$REQUESTED_TAG" --change maintenance
```

## Check the version before preparing a release

From the package repository, run the read-only check with the proposed tag.
Replace the example with your requested version.

```bash
REQUESTED_TAG=v0.1.1
python3 scripts/release.py check-version "$REQUESTED_TAG"
```

The check uses this package's latest published final GitHub release. From
`v0.1.0`, the allowed next versions are `v0.1.1`, `v0.2.0`, and `v1.0.0`.
Increment one component by one and reset all lower components to zero.
Use three decimal components without leading zeros. Put the `v` only in
the tag. For a new repository, the first release can use any valid base
version, such as `v0.1.0`, once GitHub confirms there is no published final.

For an explicit prerelease, use the same allowed base with an `aN`, `bN`,
or `rcN` suffix, an optional `.devN`, or just `.devN`. Examples include
`v0.1.1rc1` and `v0.2.0a1.dev2`. GitHub marks these as prereleases, so they
do not advance the final release baseline.

Pull request CI checks changes to the package version before preparing the
image. The release workflow checks again when the protected tag is pushed.
A failed lookup stops the check. Resolve the error before tagging.

## Qualify the source

1. Set the intended version in `pyproject.toml`. Check the Conda build number and string in `conda-recipe/meta.yaml`.
   Write the opening of the GitHub release notes in `docs/releases/v<version>.md` as part of the same PR. Lead with what workflow users can do or what changes for them. Include any upgrade steps, access requirements, or compatibility changes they need to act on. The publisher adds the tested install command, the workflow example, and a collapsed section with checksums and test evidence. See [the v0.1.0 summary](releases/v0.1.0.md) for an example.
2. Leave `src/gwflow_bwa_mem_alignment/image-manifest.json` equal to `{}`.
3. Merge the reviewed change through the protected default branch.
4. Wait for the default-branch push run of `ci.yml` to complete successfully.
5. When authorized to publish, tag that commit with `v` followed by the exact package version.

CI and releases use the same `build-<fingerprint>` tag. The fingerprint covers the pinned base, platform, image definition, files and modes under `images/runtime/`, environment locks, build options, and image tools. Changes confined to Task code or the package version preserve the fingerprint.

Pull requests, including forks and Dependabot, look up the public GHCR manifest anonymously. CI uses GHCR's public bearer (`QQ==`) for this request because a repository-scoped anonymous token request can fail before the first push. The image step needs no GitHub credentials or package permissions.

- **Reused verified SIF** means the manifest matched the fingerprint. The script checks the manifest digest against the response bytes, pulls by immutable digest with caching disabled, and checks the SIF size and SHA-256 against its layer.
- **Built and verified local SIF** follows a manifest HTTP 404 with only `MANIFEST_UNKNOWN` or `NAME_UNKNOWN` errors. This also covers a new package before its first publication. Only the release workflow publishes, so an unpublished fingerprint can require another local build in a later run.
- Authentication errors, network failures, unexpected responses, and verification failures stop the job. Check GHCR visibility and the logged fingerprint before retrying.

Both paths compare the embedded definition, run the Apptainer tests, and check every embedded lock and installed package hash. CI then builds the noarch Conda package and runs installed unit and integration tests in a fresh environment for gwflow 1.2.1 and the latest stable 1.x, once each.

After a merge, the push run can reuse a successful pull request run. It compares Git tree hashes, which identify the files and paths in each checkout. If the hashes match and the test evidence is available, the push run links to the pull request run in its summary. Otherwise, it runs the full qualification. The release guard requires a successful `gwflow-ci` check on the default-branch push run for the tagged commit.

## Follow the publication

The workflow serializes releases and allows the active release to finish. GitHub queues up to 100 pending releases in this group. [GitHub concurrency documentation](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency)

The release workflow uses authenticated GHCR lookup and the same image checks as CI.

The image upload job checks the fingerprint tag again. It publishes the tested SIF through Apptainer ORAS transport on a miss. Before the Conda build starts, the image upload job checks that GHCR reports public visibility. It pulls the digest with an empty cache and no credentials, compares the SIF checksum, and tests the pulled file. The manifest digest identifies the registry object. The SIF SHA-256 identifies the local file. [Apptainer registry guide](https://apptainer.org/docs/user/latest/registry.html)

The package build copies the working sources, injects `runtime.registry_ref` and `runtime.sif_sha256` into the copy, and disables Conda's automatic upload. The workflow saves the Conda file, `release.json`, and `SHA256SUMS` before testing. The qualification job installs the saved artifact and runs both test suites. The integration fixture starts with an empty gwflow image cache and checks that the automatically pulled SIF matches the released checksum.

The upload job compares any existing Anaconda.org distribution with the saved checksum and file contents. A fresh channel environment then installs the exact version and build using a new package cache. The channel test checks the downloaded bytes, installed Conda record, embedded image manifest, and full fixture. Each test job saves the environment lock, unit log, and fixture evidence with its run attempt. The release notes contain the tested installation command.

## Resume a run

Open the existing tagged run. Inspect the failed job and its logs. Correct the transient credential, registry, channel-indexing, or runner issue. Rerun the failed jobs in the same run. Request a rerun only when authorized to execute the workflow.

Once a final release is published, a new authorization for that same version fails the version check. Before publication, a complete rerun checks for the original `sif-candidate` and `release-package` artifacts by run ID. It verifies saved checksums and source identities. The workflow reuses any matching remote SIF, Conda distribution, or release. A conflict stops publication. Investigate it before deciding on a new release identity. Keep saved artifacts available through the retry period.

## Use a released build

Use the exact channel, version, build, and gwflow version in the GitHub release notes. The installed package supplies its digest-pinned ORAS reference to gwflow. The frontend downloads the public image anonymously on the first pull. Set `GWFLOW_IMAGE_CACHE` if the default cache path is not shared with the workers. Follow the [job preview steps](../README.md#size-and-preview-jobs).
