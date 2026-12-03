# Sourced by the hooks in this directory (not a hook itself): sets PYTHON to an interpreter that can
# run the personal-data guard, or refuses the commit.
#
# Refusing is deliberate. A hook that quietly skips its check when the tools are missing passes on
# exactly the machine where nobody would notice, and the commit it lets through is the one the check
# exists for. Skipping stays possible, but as a visible choice: git commit --no-verify.
#
# Uses shell builtins only, so it behaves the same whatever is (or is not) on PATH.

guard_unavailable() {
    echo "$HOOK_NAME: refused -- $1" >&2
    echo "  The personal-data guard has to run before a commit. Set up the project environment:" >&2
    echo "    uv sync --extra mcp --extra test --locked" >&2
    echo "  (without uv: python -m pip install -e \".[test]\")." >&2
    echo "  To commit without the check, as a deliberate choice: git commit --no-verify" >&2
    exit 1
}

if [ -x ".venv/Scripts/python.exe" ]; then
    PYTHON=".venv/Scripts/python.exe"          # Windows
elif [ -x ".venv/bin/python" ]; then
    PYTHON=".venv/bin/python"                  # POSIX
elif command -v python3 >/dev/null 2>&1; then
    PYTHON="python3"
elif command -v python >/dev/null 2>&1; then
    PYTHON="python"
else
    guard_unavailable "no Python found."
fi

if ! "$PYTHON" -c "import pytest" >/dev/null 2>&1; then
    guard_unavailable "pytest is not installed for $PYTHON."
fi
