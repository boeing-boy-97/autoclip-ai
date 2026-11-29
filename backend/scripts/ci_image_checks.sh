#!/bin/sh
# Checks that run INSIDE the built production image, from CI.
#
# Kept in a file rather than inlined in the workflow: the nested quoting of `docker run ... sh -c
# '<script>'` inside a YAML block scalar is unreadable and easy to break, and a file can be run
# locally to reproduce a CI failure exactly.
#
# This asserts the things that actually broke a deploy, in the order a deploy hits them. It needs
# no network, no database and no Redis: every value below is fake on purpose. Nothing here
# connects anywhere; it proves the image can start.
#
# Run it the way CI does:
#   docker run --rm --entrypoint sh <image> /app/scripts/ci_image_checks.sh
set -eu

say() { printf '\n== %s\n' "$1"; }

fail() {
    # `::error::` turns this into a GitHub annotation, which is readable even when the job log
    # cannot be downloaded. Without it a failure here is just "exit code 1" and no reason.
    printf '::error::%s\n' "$1" >&2
    exit 1
}

# Run a Python snippet held in a file. On failure, the tail of the traceback becomes an
# annotation, so the cause is readable without the job log.
run_python() {
    _file=$1
    if _out=$("$PYTHON_BIN" "$_file" 2>&1); then
        printf '%s\n' "$_out"
        return 0
    fi
    _one_line=$(printf '%s' "$_out" | tail -25 | tr '\n' ' ')
    printf '::error::%s failed: %s\n' "$(basename "$_file")" "$_one_line" >&2
    return 1
}

# Everything a deploy is expected to provide, so importing the application works. The application
# validates its settings at import time; a real start already has these.
export ENVIRONMENT="${ENVIRONMENT:-production}"
export SESSION_COOKIE_SECURE="${SESSION_COOKIE_SECURE:-true}"
export STORAGE_BACKEND="${STORAGE_BACKEND:-s3}"
export S3_BUCKET="${S3_BUCKET:-ci}"
export S3_ENDPOINT_URL="${S3_ENDPOINT_URL:-https://s3.example}"
export S3_ACCESS_KEY_ID="${S3_ACCESS_KEY_ID:-ci}"
export S3_SECRET_ACCESS_KEY="${S3_SECRET_ACCESS_KEY:-ci}"
export DATABASE_URL="${DATABASE_URL:-postgresql+psycopg://u:p@127.0.0.1:1/none}"
export REDIS_URL="${REDIS_URL:-redis://127.0.0.1:1/0}"
export TMP_ROOT="${TMP_ROOT:-/tmp/autoclip}"
export PASSWORD_PEPPER="${PASSWORD_PEPPER:-ci-only-pepper-value}"
# base64 of 32 bytes each; the settings reject anything else.
DEFAULT_KEY="MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="
export SECRET_KEY="${SECRET_KEY:-$DEFAULT_KEY}"
export SECRET_ENCRYPTION_KEY="${SECRET_ENCRYPTION_KEY:-$DEFAULT_KEY}"

say "entrypoint scripts are executable"
for script in start_api.sh start_worker.sh start_beat.sh release.sh; do
    if [ ! -x "/app/scripts/$script" ]; then
        fail "/app/scripts/$script is missing or not executable; dockerCommand runs it directly"
    fi
    printf '  ok  %s\n' "$script"
done

say "the interpreter the scripts use"
# `dockerCommand` bypasses ENTRYPOINT, so the scripts must find `python` on PATH themselves.
PYTHON_BIN="${PYTHON_BIN:-python}"
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
    fail "PYTHON_BIN=$PYTHON_BIN is not on PATH; start_*.sh would exit with 127"
fi
printf '  %s -> %s\n' "$PYTHON_BIN" "$(command -v "$PYTHON_BIN")"

say "the source tree is where the app expects it"
# A missing `config/` makes the scoring path fall back to the working directory, so this would
# otherwise surface much later as a confusing runtime error.
for path in /app/app/main.py /app/config/scoring.yaml /app/scripts/release.sh; do
    if [ ! -e "$path" ]; then
        fail "$path is missing from the image; check the COPY lines in backend/Dockerfile"
    fi
    printf '  ok  %s\n' "$path"
done
# The app runs as an unprivileged user; scratch space must be writable by it.
if ! touch /tmp/autoclip/.ci-write-probe 2>/dev/null; then
    fail "TMP_ROOT /tmp/autoclip is not writable by $(id -un); uploads and renders would fail"
fi
rm -f /tmp/autoclip/.ci-write-probe
printf '  ok  TMP_ROOT writable as %s\n' "$(id -un)"

say "runtime dependencies import"
cat > /tmp/_deps.py <<'PY'
import importlib
import sys

missing = []
for name in ("uvicorn", "celery", "alembic", "fastapi", "boto3", "psycopg", "PIL"):
    try:
        importlib.import_module(name)
    except Exception as exc:  # noqa: BLE001 - report every failure, not just the first
        missing.append(f"{name}: {type(exc).__name__}: {exc}")
if missing:
    print("\n".join(missing), file=sys.stderr)
    raise SystemExit(1)
print("  ok  all runtime dependencies import")
PY
run_python /tmp/_deps.py || exit 1

say "FFmpeg and its filters"
command -v ffmpeg >/dev/null 2>&1 || fail "ffmpeg is not installed; uploads, analysis and rendering fail"
ffprobe -version >/dev/null 2>&1 || fail "ffprobe is not installed"
FILTERS=$(ffmpeg -hide_banner -filters 2>/dev/null) || fail "ffmpeg could not list its filters"
# The three the rendering path actually invokes: `ass=` burned-in captions, `loudnorm` LUFS
# normalisation, `scale` geometry. Asserting on any other name would be checking a guess.
for name in loudnorm ass scale; do
    if ! printf '%s\n' "$FILTERS" | grep -q " $name "; then
        fail "ffmpeg filter '$name' is missing from this build"
    fi
    printf '  ok  %s\n' "$name"
done

say "the application constructs"
# `app/main.py` calls `create_app()` at module scope, so this is exactly what a real start does
# before it binds a port. Settings come from the environment above, never from a file.
cat > /tmp/_construct.py <<'PY'
import os
import sys

print("   python", sys.version.split()[0])
print("   cwd   ", os.getcwd())
# Running a script puts the SCRIPT's directory on sys.path, not the working directory — so
# `import app` from /tmp would fail even with cwd=/app. The real entrypoint runs uvicorn with
# /app already importable, so make that explicit rather than depending on cwd.
sys.path.insert(0, "/app")
import app.main as module

assert module.app is not None, "create_app() returned None"
routes = [r for r in module.app.routes if getattr(r, "path", "").startswith("/api/")]
assert routes, "no /api/ routes registered"
print(f"  ok  app constructed with {len(routes)} /api/ routes")
PY
cd /app
run_python /tmp/_construct.py || exit 1

printf '\nAll image checks passed.\n'
