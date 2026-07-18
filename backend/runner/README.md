# RepoPilot pytest runner

Build the administrator-controlled local test image:

```bash
make runner-image
```

The command prints a content-addressed `sha256:...` image ID. Put that exact
value in a server-owned repository catalog entry as `container_image`.
RepoPilot runs it with `--pull=never`; a missing image fails closed instead of
being downloaded or replaced by a mutable tag.

This small image supports the current Python/pytest repository profile only.
Other languages need separate reviewed, digest-pinned images and command
allowlists; repository requests cannot choose an image or arbitrary command.
