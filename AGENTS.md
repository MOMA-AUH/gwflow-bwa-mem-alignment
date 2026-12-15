# Documentation style

Use US English in documentation. Use the Oxford comma in lists of three or more items.

# Release preparation

Before preparing a release, [check the requested tag](docs/releasing.md#check-the-version-before-preparing-a-release)
with `python3 scripts/release.py check-version "$REQUESTED_TAG"`. Include the leading
`v` and resolve any error before making release changes.
