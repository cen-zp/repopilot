# RepoPilot pytest runner

Build the administrator-controlled local test image:

```bash
make runner-image
```

The command prints a content-addressed `sha256:...` image ID. Put that exact
value in a server-owned repository catalog entry as `container_image`.
RepoPilot runs it with `--pull=never`; a missing image fails closed instead of
being downloaded or replaced by a mutable tag.

This small image supports repositories whose tests need only Python and pytest.
Python projects with third-party dependencies, and all other languages, need
separate reviewed, digest-pinned images and command allowlists; repository
requests cannot choose an image or arbitrary command.

After building the image, run the end-to-end trusted-worktree smoke with the
immutable ID printed by `make runner-image`:

```bash
cd backend
UV_CACHE_DIR=../.cache/uv uv run python scripts/smoke_trusted_worktree.py \
  --image sha256:<64-hex-image-id>
```

`--docker-path` is optional when Docker is already discoverable. The equivalent
environment variables are `REPOPILOT_RUNNER_IMAGE` and `REPOPILOT_DOCKER_PATH`.

The script uses a temporary Git repository, `DemoProvider`, the real durable
queue/lease path, both artifact-bound approvals, and `DockerContainerExecutor`.
It does not load project `.env` settings or call a paid model. Success also
asserts that containerized pytest passed, the source checkout was unchanged,
and the completed managed worktree was removed.
