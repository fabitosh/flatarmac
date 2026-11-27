set positional-arguments

# Optional region when several are set up (e.g. `just region=bern serve`)
region := ""
_flatarmac := "uv run flatarmac" + if region != "" { " --region " + region } else { "" }

[private]
@default:
    just --list

# Download the prebuilt greater Zürich region
download:
    uv run flatarmac download

# Set up a new region around a place (fetch, tracks, build)
setup place *args:
    uv run flatarmac setup "$@"

# Start the web UI (http://localhost:8765)
serve *args:
    {{_flatarmac}} serve "$@"

# Rebuild the scored network tables for the region
[group('dev')]
build:
    {{_flatarmac}} build

# Run ruff checks and the test suite
[group('dev')]
check *args:
    uv run ruff check
    uv run ruff format --check
    uv run pytest "$@"
