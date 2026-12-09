# Release process

1. Update the version in `pyproject.toml` and `mcpb/manifest.json` and both README download links on `main`. Update `uv.lock` with `uv lock`. If dependencies change, regenerate `requirements.txt` with `uv export --format requirements-txt --locked --no-dev --no-emit-project --no-hashes --no-header --no-annotate > requirements.txt`. Run `bash build-mcpb.sh` and commit the new package in `dist/`.
2. Push an annotated `vX.Y.Z` tag for that commit. **Prepare GitHub Release** runs the tests and the offline demo, checks the committed package against a rebuild, and creates a GitHub Release draft with the original package and its `SHA256SUMS`.
3. Review the notes and the draft assets, then publish the stable Release from GitHub or with `gh release edit vX.Y.Z --draft=false`.
4. **Publish to MCP Registry** checks the public assets against the tag and publishes the release over GitHub OIDC. Verify the Registry version and its SHA-256 in the run log. For a retry, rerun the job or dispatch it with the already-published tag. An existing version succeeds only if its published metadata, package URL, and checksum match.

Keep published tags and their assets fixed. To update the package, build and publish a new version.

## Publish the directory plugins and standalone MCP server

From a clean checkout of `main`, build and validate the directory packages in a fresh output directory.

```sh
python3.11 build-directory-plugins.py build/directory-review
claude plugin validate --strict build/directory-review
claude plugin validate --profile directory --strict build/directory-review/claude
```

Once the source is on GitHub, dispatch **Publish Directory Plugins** with `gh workflow run publish-plugins.yml --ref main`. It tests and builds both packages from the shared lock, then publishes the `plugin-distribution` branch and the `plugins-vX.Y.Z` tag together. Rerunning the same version with identical package contents succeeds without moving the tag. Change the project version before publishing different contents.

Verify the new tag by installing both plugins and starting the standalone `stdio/` package in a local MCP host. [Published installation guide](https://github.com/wangtao9090/cli-agent-runner/tree/plugin-distribution)

This workflow publishes only the plugin distribution. The ordinary MCPB release and its MCP Registry listing follow the process above.
