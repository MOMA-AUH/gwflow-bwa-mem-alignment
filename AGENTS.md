# Documentation style

Use US English in documentation. Use the Oxford comma in lists of three or more items.

# Release preparation

Before preparing a release, [check the requested tag](docs/releasing.md#check-the-version-before-preparing-a-release)
with `python3 scripts/release.py check-version "$REQUESTED_TAG"`. Include the leading
`v` and resolve any error before making release changes.

Review the changes since the last published final and follow
[the versioning convention](docs/releasing.md#choose-the-version-component).
Pass `--change` with `new-tool`, `tool-upgrade`, `maintenance`, or `major`
to the check above. Adding a tool to a workflow or upgrading a standalone
tool's underlying application increments Y. Changes to existing usage,
including new tasks, retained outputs, and wrapper dependency pins, increment Z.
For a stable v1.0.0 or a major redesign, increment X. If the requested
component differs, warn the user before preparing the release, explain why,
and suggest the matching tag. Keep the requested version unless the user
changes it. A warning cannot override a failed version check.
