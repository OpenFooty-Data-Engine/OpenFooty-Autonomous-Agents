# Worker dependencies

The isolated executor runs target test commands with no network access. All
imports must be present in the image before the task starts.

## Current image

`.github/isolated-worker.Dockerfile` builds `openfooty-agent-executor:runtime`.
It contains the Python runtime, the test tools used by the approved targets,
and the packages those targets import. The coordinator passes the image name
through `OPENFOOTY_EXECUTOR_IMAGE`.

## Adding a target

1. Add the target's runtime and test dependencies to the Dockerfile.
2. Rebuild locally and run the target's exact trusted test command with
   `--network none`.
3. Run the offline acceptance suite: `python -m unittest discover -s tests`.
4. Keep the image tag stable. Do not install from the target's requirements
   files at task time; that needs network access and is not reproducible.

## Per-target images

A single shared image is simplest while targets share a Python version and
dependency set. If a target needs conflicting versions, build one image per
target and set `OPENFOOTY_EXECUTOR_IMAGE` per worker or per target. Do not let
a task choose its own image.
