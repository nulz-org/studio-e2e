#!/usr/bin/env bash
set -euo pipefail

MODE="compare"
STUDIO_DIR="/workspace/studio"
E2E_DIR="/workspace/studio-e2e"
STUDIO_PYTHON=""
ARTIFACTS_DIR="/workspace/studio-e2e/artifacts/visual-docker"
GOLDENS_DIR="/workspace/studio-e2e/visual/goldens"
ALWAYS_REPORT=0

# Keep the container Linux venv separate from any host-mounted .venv.
export UV_PROJECT_ENVIRONMENT="${UV_PROJECT_ENVIRONMENT:-/tmp/nulz-e2e-venv}"
export UV_CACHE_DIR="${UV_CACHE_DIR:-/tmp/uv-cache}"

ACTIVE_XVFB_PID=""
ACTIVE_WM_PID=""

usage() {
  cat <<'EOF'
Usage: nulz-e2e-run-visual [options]

Options:
  --mode compare|update|sanity  Visual regression mode (default: compare)
  --studio-dir PATH             Path to nulz studio checkout (default: /workspace/studio)
  --e2e-dir PATH                Path to nulz studio-e2e checkout (default: /workspace/studio-e2e)
  --studio-python PATH          Optional Python interpreter with studio Qt dependencies
  --artifacts-dir PATH          Output directory for reports and failure artifacts
  --goldens-dir PATH            Directory containing visual golden images
  --always-report               Emit HTML visual diff report even when all checks pass
  -h, --help                    Show this help message
EOF
}

require_value() {
  if [[ $# -lt 2 ]]; then
    echo "error: missing value for option $1" >&2
    exit 2
  fi
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --mode)
      require_value "$@"
      MODE="$2"
      shift 2
      ;;
    --studio-dir)
      require_value "$@"
      STUDIO_DIR="$2"
      shift 2
      ;;
    --e2e-dir)
      require_value "$@"
      E2E_DIR="$2"
      shift 2
      ;;
    --studio-python)
      require_value "$@"
      STUDIO_PYTHON="$2"
      shift 2
      ;;
    --artifacts-dir)
      require_value "$@"
      ARTIFACTS_DIR="$2"
      shift 2
      ;;
    --goldens-dir)
      require_value "$@"
      GOLDENS_DIR="$2"
      shift 2
      ;;
    --always-report)
      ALWAYS_REPORT=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "error: unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

case "$MODE" in
  compare|update|sanity)
    ;;
  *)
    echo "error: invalid --mode '$MODE' (expected compare, update, or sanity)" >&2
    exit 2
    ;;
esac

cleanup_x11() {
  if [[ -n "${ACTIVE_WM_PID:-}" ]]; then
    kill "$ACTIVE_WM_PID" 2>/dev/null || true
    wait "$ACTIVE_WM_PID" 2>/dev/null || true
    ACTIVE_WM_PID=""
  fi
  if [[ -n "${ACTIVE_XVFB_PID:-}" ]]; then
    kill "$ACTIVE_XVFB_PID" 2>/dev/null || true
    wait "$ACTIVE_XVFB_PID" 2>/dev/null || true
    ACTIVE_XVFB_PID=""
  fi
}

trap cleanup_x11 EXIT INT TERM

provision_studio_python() {
  local qt_env="/tmp/nulz-studio-qt-env"
  local lock_file="$STUDIO_DIR/nulz/requirements-qt-test-linux.lock"
  local stamp_file="$qt_env/.requirements-qt-test-linux.sha256"

  if [[ ! -f "$lock_file" ]]; then
    echo "error: studio Qt lock file not found: $lock_file" >&2
    exit 1
  fi

  local lock_hash
  lock_hash="$(sha256sum "$lock_file" | awk '{print $1}')"
  local existing_hash=""
  if [[ -f "$stamp_file" ]]; then
    existing_hash="$(cat "$stamp_file")"
  fi

  if [[ ! -x "$qt_env/bin/python" || "$existing_hash" != "$lock_hash" ]]; then
    echo "Provisioning studio Qt environment at $qt_env from $lock_file"
    uv venv --no-config --clear --python 3.11 "$qt_env"
    uv pip install --no-config --python "$qt_env/bin/python" \
      --require-hashes --no-deps --only-binary :all: \
      -r "$lock_file"
    printf '%s\n' "$lock_hash" >"$stamp_file"
  fi

  STUDIO_PYTHON="$qt_env/bin/python"
}

start_xvfb_wm() {
  local display="$1"
  local geometry="$2"

  cleanup_x11

  Xvfb "$display" -screen 0 "$geometry" -dpi 96 -nolisten tcp &
  ACTIVE_XVFB_PID=$!

  local ready=0
  local attempt
  for attempt in $(seq 1 50); do
    if ! kill -0 "$ACTIVE_XVFB_PID" 2>/dev/null; then
      echo "error: Xvfb exited early for display $display ($geometry)" >&2
      cleanup_x11
      return 1
    fi
    if xdpyinfo -display "$display" >/dev/null 2>&1; then
      ready=1
      break
    fi
    sleep 0.2
  done

  if [[ "$ready" -ne 1 ]]; then
    echo "error: timed out waiting for Xvfb on display $display" >&2
    cleanup_x11
    return 1
  fi

  DISPLAY="$display" openbox >/dev/null 2>&1 &
  ACTIVE_WM_PID=$!

  for attempt in $(seq 1 25); do
    if ! kill -0 "$ACTIVE_WM_PID" 2>/dev/null; then
      echo "error: openbox exited early for display $display" >&2
      cleanup_x11
      return 1
    fi
    if xprop -display "$display" -root _NET_SUPPORTING_WM_CHECK >/dev/null 2>&1; then
      break
    fi
    sleep 0.2
  done
}

run_pytest_common() {
  local display="$1"
  shift

  DISPLAY="$display" uv run --project "$E2E_DIR" pytest -v \
    "$@" \
    --studio-dir "$STUDIO_DIR" \
    --studio-python "$STUDIO_PYTHON" \
    --qpa-platform xcb \
    --artifacts-dir "$ARTIFACTS_DIR"
}

run_pytest_visual() {
  local display="$1"
  shift

  local extra_args=()
  if [[ "$ALWAYS_REPORT" -eq 1 ]]; then
    extra_args+=(--visual-always-report)
  fi

  run_pytest_common "$display" \
    "$@" \
    --visual-mode "$MODE" \
    --visual-goldens-dir "$GOLDENS_DIR" \
    --visual-report-dir "$ARTIFACTS_DIR/visual-report" \
    ${extra_args[@]+"${extra_args[@]}"}
}

run_under_xvfb() {
  local display="$1"
  local geometry="$2"
  shift 2

  local status=0
  start_xvfb_wm "$display" "$geometry" || return $?
  run_pytest_visual "$display" "$@" || status=$?
  cleanup_x11
  return "$status"
}

if [[ -z "$STUDIO_PYTHON" ]]; then
  provision_studio_python
fi

if [[ ! -x "$STUDIO_PYTHON" ]]; then
  echo "error: studio Python executable not found or not executable: $STUDIO_PYTHON" >&2
  exit 1
fi

mkdir -p "$ARTIFACTS_DIR" "$ARTIFACTS_DIR/visual-report"

echo "Visual runner mode: $MODE"
echo "Studio dir: $STUDIO_DIR"
echo "Studio python: $STUDIO_PYTHON"
echo "E2E dir: $E2E_DIR"
echo "Goldens dir: $GOLDENS_DIR"
echo "Artifacts dir: $ARTIFACTS_DIR"
echo "Resolved fonts: sans=$(fc-match sans-serif), serif=$(fc-match serif), mono=$(fc-match monospace)"

EXIT_CODE=0

echo "=== Display phase 1: :99 (1600x1000x24) ==="
if start_xvfb_wm ":99" "1600x1000x24"; then
  run_pytest_visual ":99" suites/test_visual_regression.py -k "not dark_2x" || EXIT_CODE=$?
  run_pytest_common ":99" suites/test_docks_and_dnd.py -k "xvfb_xdotool" || EXIT_CODE=$?
  cleanup_x11
else
  EXIT_CODE=$?
fi

echo "=== Display phase 2: :100 (2880x1800x24) ==="
run_under_xvfb ":100" "2880x1800x24" suites/test_visual_regression.py -k "dark_2x" || EXIT_CODE=$?

exit "$EXIT_CODE"
