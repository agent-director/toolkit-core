# Toolkit Core

The baseline public toolkit for Agent Director: tools that read, write and edit files inside an agent's workspace. This repository ships two artifacts:

- **Definitions**: YAML files under `definitions/`. There is one, the integration `toolkit-core-fs`, which starts the MCP server in the sandbox.
- **An MCP server image**: `ghcr.io/agent-director/toolkit-core-mcp`, a FastMCP server that speaks stdio.

## Tools

The MCP server gives an agent three tools for the files in its workspace:

| Tool | Arguments | What it does |
|------|-----------|--------------|
| `read_file` | `path` | Returns the content of a UTF-8 text file |
| `write_file` | `path`, `content` | Creates a file or replaces all of its content; the directory must exist |
| `edit_file` | `path`, `old_string`, `new_string` | Replaces the one exact occurrence of `old_string`; fails when there is none or more than one |

**Storage.** The server keeps nothing between calls and needs no storage of its own. It works on the agent's existing workspace, which the sandbox mounts.

**Confinement.** The workspace is the directory named by `TOOLKIT_WORKSPACE_ROOT`, by default `/workspace`. It must be an absolute path to an existing directory and not `/`; otherwise the server does not start. The tools treat every argument as untrusted:

- `path` is relative to the workspace. Absolute paths, `..` and NUL bytes are refused.
- Symbolic links are followed only while they stay inside the workspace, also when a link is swapped in during the call.
- The workspace should be a volume of its own. If it is a directory on a larger filesystem, another process that moves a directory out of the workspace during a call can take that call's write with it.
- The tools do not check who else can write to the workspace. Every process in the sandbox that can reach it should run as the same user.
- Only regular files are opened, not directories, FIFOs, sockets or devices.
- Files with more than one hard link are not written to, because another name may be outside the workspace. They can be read, so do not hard-link private files into the workspace.
- A write replaces the file in one step and keeps its read, write and execute bits. The file then belongs to the user the server runs as, and other metadata, such as access control lists, is lost. A new file gets mode 0644, less what the umask removes.
- Server processes that share a workspace take turns changing files in the same directory, so no edit is lost. They lock the directory with `flock`, which adds no files; the filesystem must support it. A call fails when it cannot get the lock within 10 seconds. Programs that do not take this lock can still change a file at the same moment.
- Error messages contain no absolute paths.

**Size limits.** A file may be at most 1 MiB (1,048,576 bytes) when it is read, and before and after an edit. `content`, `old_string` and `new_string` may each be at most 1 MiB as UTF-8. A `path` may have at most 4,096 characters, 64 directory levels and 40 symbolic links.

## Development

You need Python 3.14, [uv](https://docs.astral.sh/uv/), GNU Make, Git and, for the image targets, Docker.

```sh
git clone git@github.com:agent-director/toolkit-core.git
cd toolkit-core
make test validate-definitions
```

Work on a branch and open a pull request. CI runs the same targets.

- `make test` runs the tests with the dependencies in `uv.lock`.
- `make validate-definitions` validates `definitions/` against the platform contracts.
- `make lock` updates `uv.lock` after you change the dependencies. Commit the result; the image builds from it.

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
| `make scan-secrets` | Scan the repository history for secrets |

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

This toolkit leaves out the template's Nexus worker (`include_nexus: false` in `.copier-answers.yml`). See the platform repository's `tools/toolkit-template/ARCHITECTURE.md` for how to add it.
