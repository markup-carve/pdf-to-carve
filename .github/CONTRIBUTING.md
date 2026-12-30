# Contributing

Use Python 3.10 or newer and install the development environment with
`uv sync --extra dev`. Before submitting a change, run the lint, formatting,
test, and build commands from the [development guide](../docs/development.md).

Extraction JSON is an external contract. Add validation, serialization, and
round-trip tests when changing it. Provider-specific response shapes must stay
behind the provider boundary; deterministic conversion must remain usable
without credentials or network access.

## Releasing

Releases are built and published by `.github/workflows/release.yml`. The
maintainer prepares a draft GitHub release with notes and a tag name, then
dispatches the workflow with the version number. Its build job checks the
package version against the proposed tag and verifies the distributions.
After approval through the `pypi` environment, the publish job creates the
tag, uploads to PyPI, and publishes the draft notes. Do not push a release tag
by hand; the tag-push workflow rejects it.

The `pypi` environment needs an authorized reviewer and a PyPI publishing
credential. The publish job uses a configured `PYPI_API_TOKEN` when present;
otherwise it uses PyPI Trusted Publishing through OIDC.
