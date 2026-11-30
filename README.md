# Anno mod.io Upload

Upload existing GitHub release ZIPs to mod.io for Anno 1800 and Anno 117.
No source checkout or build-tools installation is needed.

```yaml
name: Upload to mod.io
on:
  release:
    types: [released]
permissions:
  contents: read
jobs:
  upload:
    runs-on: ubuntu-latest
    concurrency:
      group: modio-${{ github.event.release.id }}
      cancel-in-progress: false
    steps:
      - uses: jakobharder/anno-modio-upload@v1
        with:
          modio-token: ${{ secrets.MODIO_TOKEN }}
```

Create the repository secret `MODIO_TOKEN` with a mod.io OAuth token with write
permission. The optional `github-token` input defaults to `github.token` and
needs `contents: read`, including for private repositories.

Publishing a stable draft or promoting an existing prerelease to stable triggers
the action. Drafts and prereleases are not uploaded. It uses the ZIP assets
attached to that release, never GitHub's generated source archives or rebuilt mods.
Build release ZIPs with annomod v3 through
[anno-mod-build](https://github.com/jakobharder/anno-mod-build).

The main `modinfo.json` must be at the ZIP root or inside its enclosing mod folder:

- `Anno: 7` (or omitted) selects Anno 1800; `Anno: 8` selects Anno 117.
- `ModioResourceId` identifies the destination. Missing IDs skip the ZIP.
- `Version` identifies the uploaded mod version, independently of the release tag.
- A matching version chapter in the main mod's `README.md` supplies the changelog.
  The GitHub release body is the fallback when those notes are absent or empty.

Nested bundled mods are never uploaded independently. Shared packages without
mod.io IDs are skipped. Ambiguous main metadata or multiple ZIPs targeting the
same mod are rejected. All ZIPs and existing versions are checked before uploading.

Retries skip an existing version with an identical ZIP MD5. An existing version
with different bytes fails rather than replacing it. Successful uploads are
marked active. Failures fail the job; POST uploads are not retried blindly.
The step summary lists uploaded and skipped packages.

The action uses Python 3.12 and curl. The Add Modfile endpoint supports ZIPs up to
500 MiB; larger files require mod.io's multipart protocol and are rejected here.
Publishing a release through another workflow using `GITHUB_TOKEN` does not
trigger a subsequent workflow; manual publication in GitHub's UI does.

## Version policy and development

`@v1` tracks compatible tested action releases. Pin an exact version or commit
for a fixed implementation. This action does not depend on an annomod release.

```sh
python -m unittest discover -s tests -p '*_test.py'
```

CI runs the tests on Windows, Linux and macOS.
