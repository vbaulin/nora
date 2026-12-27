# Contributing to nora

Thanks for helping improve nora. Contributions can be instrument skills,
research analyses, application packs, documentation, tests, and fixes to the
executor or board integrations.

## Before you start

- Read [`README.md`](README.md), [`AGENTS.md`](AGENTS.md), and the relevant
  guide under [`docs/`](docs).
- Security issues belong in the private channel described in
  [`SECURITY.md`](SECURITY.md), not in a public issue or pull request.
- Keep changes focused. Do not commit board binaries, model files, local
  config, secrets, backups, or generated benchmark artifacts; the root
  [`.gitignore`](.gitignore) covers the common cases.
- Vineyard-specific application skills and provisioning scripts live in the
  application repository, not in this repository. Nora keeps the executor,
  research engine, proactive field agent, notifier, and shared contracts.

## Development checks

Run the checks relevant to your change before opening a pull request. The
Python tests build the tutorial site, so they import `Markdown` from the
hashed documentation requirements as well as `pytest`:

```bash
python3 -m pip install pytest==8.4.2
python3 -m pip install --require-hashes --requirement requirements-docs.txt
python3 -m pytest tests -q
go test ./...
go vet ./...
go build ./...
```

For a hardware-side change, keep the hardware boundary intact: route device
access through skills, tasks, or native executor handlers rather than direct
shell probing, and preserve the documented network defaults (executor MCP and
federated listeners bind to loopback by default; non-loopback binding requires
`NORA_API_TOKEN`).

## Skills and tasks

- A skill lives in `skills/<name>/` with a `SKILL.md` manifest and an
  executable implementation. New or learned skills must be validated before
  promotion.
- Use hyphenated skill `name:` fields in `SKILL.md` even when the directory
  uses underscores.
- Long-running tasks use a `repeat` block and a `journal_path`; keep examples
  in version control with `status: template` until they are intentionally
  activated.
- Document new behavior in the relevant guide under `docs/` and update
  examples and links when you move or rename files.

## Pull requests

Describe the problem, the change, and the verification you ran. Keep unrelated
refactoring out of the same change. By contributing, you agree that your
contribution is licensed under the repository's [`LICENSE`](LICENSE) (MIT).
