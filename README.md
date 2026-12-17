# Xpedtr

Local-first control plane for AI agent teams. Xpedtr coordinates work across
multiple agent harnesses and repositories, with a web UI for monitoring and
configuration.

Xpedtr is under development; see the specification for the current scope.

## Install

Install [uv](https://docs.astral.sh/uv/) and Git first, then run:

```sh
curl -fsSL https://raw.githubusercontent.com/apohl79/xpedtr/main/scripts/install/install.sh | sh
```

The installer installs Xpedtr from the repository's `main` branch as an
isolated `uv` tool. Run it again to upgrade. Ensure the `uv` tool executable
directory is on your `PATH` (`uv tool update-shell` can configure it).

To install from a local checkout instead:

```sh
uv tool install --upgrade .
```

The installer does not start the daemon or configure a factory.

## Use

```sh
xpedtr service install      # run the daemon at login
xpedtr harness detect       # finds Xkodr, Codex, Claude, ...; reads each harness's own model list
xpedtr harness default claude
xpedtr factory create demo --repo ~/code/app
xpedtr role configure team-lead --harness codex --model default
xpedtr ui                   # opens the web UI in your browser
```

Models always come from the harnesses; there is no manual model configuration.
Roles without their own harness use the default harness, and the harness picks
its model. The CLI shows summaries, tables, and labeled details by default.
For example, `xpedtr factory list` shows names, statuses, and IDs. Agents and
scripts can use `xpedtr factory list --json` for the complete, stable JSON result.

## Project status

See [the product and implementation spec](docs/spec.md).
