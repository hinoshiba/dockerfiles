# Package install "cooldown" (supply-chain hardening)

To reduce exposure to supply-chain attacks — where a freshly published, and
possibly compromised, package version is pulled in the moment it appears — the covered
package installers below only adopt releases that have
been **public for at least 14 days** (`COOLDOWN_DAYS`).

A two-week quarantine gives the wider community time to detect and pull a
malicious release before it lands in our images. Each ecosystem is handled with
its **native** mechanism wherever one exists, so there is no bespoke tooling to
maintain.

## What is covered

| Ecosystem | Where | Mechanism |
| --- | --- | --- |
| PyPI (pip) | `workbench`, `claude-codex`, `python`, `cvemaker`, `templates/python` | `pip install --uploaded-prior-to P<COOLDOWN_DAYS>D` — pip's native flag (ISO-8601 duration) limits the **whole** resolution, including transitive dependencies, to releases uploaded at least `COOLDOWN_DAYS` days ago. |
| npm | `workbench`, `claude-codex`, `node` | `npm install --before=<today − COOLDOWN_DAYS>` — npm's native flag; only versions published before the cutoff are eligible. |
| vim plugins (git) | `workbench` | `vim-plugin-cooldown` rolls every NeoBundle plugin back to the newest commit that is ≥ `COOLDOWN_DAYS` days old (git has no native release-age flag). |

Image builds first install the reviewed pip 26.1.2 wheel, checking the SHA-256 recorded in the Dockerfile before installation. This bootstrap supports duration-based cutoffs. It installs the requested packages and then replaces itself with the newest compatible pip wheel eligible under `COOLDOWN_DAYS`, including when the window selects an older version. Generated Python projects use this bootstrap only when the image's bundled resolver predates pip 26.1. [Official bootstrap wheel and SHA-256](https://pypi.org/project/pip/26.1.2/#files) · [pip upload-time filtering](https://pip.pypa.io/en/stable/user_guide/#filtering-by-upload-time)

`vim-plugin-cooldown` lives in `dockerfiles/workbench/scripts/`.

## Tuning the window

Every image accepts a `COOLDOWN_DAYS` build argument (default `14`):

```sh
docker build --build-arg COOLDOWN_DAYS=21 ...
```

The project templates accept it as a make variable: `make d-test COOLDOWN_DAYS=21`.

## Out of scope

- **Go modules** and **Cargo crates** (used in the `go`/`rust` templates) have
  no native release-age filter — Go's is still a
  [proposal](https://github.com/golang/go/issues/76485) and Cargo only has a
  third-party wrapper — so they are intentionally **not** cooled down here.
  Their lock files (`go.sum`, `Cargo.lock`) already pin exact versions
  (including transitive ones), so new releases are never pulled in implicitly.
  Revisit once upstream ships native support.
- **apt** packages come from the distribution archive, which already applies
  its own review/stabilisation process.

- **Language toolchains** use explicitly reviewed `version/*` pins, independently
  of package cooldowns. Build arguments take these values from the checkout.
- **Startup AI plugin updates** are separate from image-build package resolution.
  ECC is pinned to a reviewed commit; its bundled MCP server has its own version
  and is not governed by `COOLDOWN_DAYS`. See [ECC setup](claude-codex/everything-claude-code.md).
