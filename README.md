# Toolkit Core

Agent Director toolkit

A toolkit for Agent Director. It ships these artifacts, built from this one repository:

- **Definitions**: YAML files under `definitions/` (add the directory with your first one) that describe integrations, models, instruction profiles, variants, agents, blocks and workflows.
- **An MCP server image**: `ghcr.io/agent-director/toolkit-core-mcp`, a FastMCP server that speaks stdio.

## Tools

The MCP server gives an agent three tools for the files in its workspace:

| Tool | Arguments | What it does |
|------|-----------|--------------|
| `read_file` | `path` | Returns the content of a UTF-8 text file |
| `write_file` | `path`, `content` | Creates a file or replaces all of its content; the directory must exist |
| `edit_file` | `path`, `old_string`, `new_string` | Replaces the one exact occurrence of `old_string`; fails when there is none or more than one |

**Confinement.** The workspace is the directory named by `TOOLKIT_WORKSPACE_ROOT`, by default `/workspace`. It must be an absolute path to an existing directory and not `/`; otherwise the server does not start. The tools treat every argument as untrusted:

- `path` is relative to the workspace. Absolute paths, `..` and NUL bytes are refused.
- Symbolic links are followed only while they stay inside the workspace, also when a link is swapped in during the call.
- Mount the workspace as its own filesystem, as an `emptyDir` or tmpfs is. On a shared filesystem, another process that moves a directory out of the workspace during a call can take that call's write with it.
- Only regular files are opened, not directories, FIFOs, sockets or devices.
- Files with more than one hard link are not written to, because another name may be outside the workspace. They can be read, so do not hard-link private files into the workspace.
- A write replaces the file in one step and keeps its permission bits. The new file belongs to the user the server runs as.
- Error messages contain no absolute paths.

**Size limits.** A file may be at most 1 MiB (1,048,576 bytes) when it is read, and before and after an edit. `content`, `old_string` and `new_string` may each be at most 1 MiB as UTF-8. A `path` may have at most 4,096 characters, 64 directory levels and 40 symbolic links.

## First run

You need Python 3.14, [uv](https://docs.astral.sh/uv/), GNU Make, Git and, for the image targets, Docker.

```sh
git init -b main
make lock test validate-definitions
git add -A
git commit -m "feat: initial toolkit"
git remote add origin git@github.com:agent-director/toolkit-core.git
git push -u origin main
```

Then make a branch, change something, push it and open the first pull request. CI runs the same targets.

- `make lock` resolves the dependencies into `uv.lock`. A new repository has none, and `make test` refuses to run without it.
- `make test` runs the tests.
- `make validate-definitions` validates `definitions/` against the platform contracts.

Commit `uv.lock`. The image builds from the lock file.

Install the Git hooks once:

```sh
make tools
.cache/bin/prek install
```

`make tools` downloads prek and betterleaks into `.cache/bin/`. It supports macOS on Apple silicon and Linux on x86_64 and arm64. On another platform, put both binaries in `.cache/bin/` yourself, with the names `prek` and `betterleaks`; `make scan-secrets` and the Git hooks look for them there.

## Adding dependencies

The template owns the pinned packages in `pyproject.toml`. Add what your server needs at runtime to the `toolkit` group; the image installs it:

```sh
uv add --group toolkit <package>
```

## Layout

| Path | Contents |
|------|----------|
| `definitions/` | YAML definitions, one file per item, in one directory per kind |
| `src/toolkit_core/mcp/` | The MCP server |
| `tests/` | Tests |
| `images/` | Dockerfile for the image |

## Make targets

| Target | What it does |
|--------|--------------|
| `make lock`, `make lock-check` | Resolve, or verify, `uv.lock` |
| `make test` | Run the tests |
| `make validate-definitions` | Check `definitions/` against the platform contracts |
| `make build-image` | Build the image (`VERSION` defaults to `dev`) |
| `make scan-local` | Scan the image for fixable HIGH and CRITICAL findings (needs [Trivy](https://trivy.dev)) |
| `make publish` | Build, scan and push the image; needs `VERSION=vMAJOR.MINOR.PATCH` and refuses `dev` |
| `make tools` | Install pinned `prek` and `betterleaks` into `.cache/bin` |

If `make scan-local` reports a finding in the base image, the fix is in the template, not in your code. Update the template (below). If no update has the fix yet, add the finding to `.trivyignore` with a comment that says why it is safe and when to remove it.

## Releasing

Push a tag named `vMAJOR.MINOR.PATCH` on a commit that is on the default branch. The CI workflow tests, builds, scans and publishes the image with that tag and, on a public repository, attests its provenance. It refuses to publish a tag whose commit is not on the default branch. Protect `v*` tags with a tag ruleset (Settings, Rules) so only maintainers can create or move them.

A tag can point to a different image later: running the publish job again for the same tag pushes again and replaces the image behind it. Whoever uses the image should pin the digest (`<image>@sha256:<digest>`, shown in the publish job's log and on the package page) and not the tag. Fix a failed or faulty release with a new patch version, not by moving the tag or running the job again.

## Updating from the template

Files such as `Makefile`, `pyproject.toml`, `images/` and `scripts/` come from the template. To update them:

```sh
git switch -c chore/template-update
uvx copier==9.19.1 update --vcs-ref <commit>
```

Resolve any conflicts, then run `make lock test validate-definitions` and commit.

Always pass the platform commit to `--vcs-ref`, so the update uses the one you chose. Without it Copier picks the newest release tag, or the latest commit when there is none.

Updates never touch `src/`, `tests/` or `definitions/`, and they do not bring back files you deleted or renamed there. Two things follow. New template files under those directories do not reach your repository. And your code does not follow API changes behind new version pins: after an update, read the pin changes (`git diff pyproject.toml`) and fix your code by hand. An update does not change this README either, but it creates it again if you deleted it.

To ship one artifact instead of two, pass `--data include_nexus=false` or `--data include_mcp=false` to `copier update`. The template's files for the left-out artifact go away, but yours stay. Delete by hand its `src/toolkit_core/nexus/` or `src/toolkit_core/mcp/` directory, its tests under `tests/`, and, for the MCP server, its integration in `definitions/integrations/` and the `integrations` entries that name it. Passing `=true` again brings back the template's files, but not your `src/`, `tests/` and `definitions/` files; copy those from a fresh render. See the platform repository's `tools/toolkit-template/ARCHITECTURE.md` for details.
