#!/usr/bin/env bash
set -euo pipefail

# Read-only native architecture & platform-manifest assertion helper for CI.
# Prevents silent QEMU emulation or accidental cross-arch fallbacks.

EXPECTED_ARCH=""
IMAGES=()
CONTAINERS=()
MANIFEST_DUAL=()

usage() {
  cat <<'EOF'
Usage: verify_ci_arch.sh --expected-arch <amd64|arm64> [options]

Options:
  --images <img...>          Assert each pulled local image matches --expected-arch.
  --containers <name...>     Assert each container's image matches --expected-arch.
  --manifest-dual <img...>   Assert each registry manifest lists both linux/amd64 and linux/arm64.
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --expected-arch)
      EXPECTED_ARCH="${2:-}"
      shift 2
      ;;
    --images)
      shift
      while [ "$#" -gt 0 ] && [[ "$1" != --* ]]; do
        IMAGES+=("$1")
        shift
      done
      ;;
    --containers)
      shift
      while [ "$#" -gt 0 ] && [[ "$1" != --* ]]; do
        CONTAINERS+=("$1")
        shift
      done
      ;;
    --manifest-dual)
      shift
      while [ "$#" -gt 0 ] && [[ "$1" != --* ]]; do
        MANIFEST_DUAL+=("$1")
        shift
      done
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "ERROR: Unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

case "$EXPECTED_ARCH" in
  amd64) EXPECTED_UNAME="x86_64" ;;
  arm64) EXPECTED_UNAME="aarch64" ;;
  *)
    echo "ERROR: --expected-arch must be 'amd64' or 'arm64' (got '${EXPECTED_ARCH}')." >&2
    exit 2
    ;;
esac

ACTUAL_UNAME="$(uname -m)"
echo "HOST_UNAME=${ACTUAL_UNAME} EXPECTED_UNAME=${EXPECTED_UNAME} EXPECTED_ARCH=${EXPECTED_ARCH}"
if [ "$ACTUAL_UNAME" != "$EXPECTED_UNAME" ]; then
  echo "ERROR: Host uname -m (${ACTUAL_UNAME}) does not match expected (${EXPECTED_UNAME})." >&2
  exit 1
fi

DOCKER_ARCH="$(docker info --format '{{.Architecture}}')"
DOCKER_VER="$(docker version --format '{{.Server.Version}}' 2>/dev/null || echo unknown)"
echo "DOCKER_ARCH=${DOCKER_ARCH} DOCKER_VERSION=${DOCKER_VER}"
if [ "$DOCKER_ARCH" != "$EXPECTED_UNAME" ] && [ "$DOCKER_ARCH" != "$EXPECTED_ARCH" ]; then
  echo "ERROR: Docker Engine architecture (${DOCKER_ARCH}) does not match expected (${EXPECTED_UNAME}/${EXPECTED_ARCH})." >&2
  exit 1
fi

for img in "${IMAGES[@]}"; do
  IMG_ARCH="$(docker image inspect --format '{{.Architecture}}' "$img")"
  echo "IMAGE_ARCH ${img} -> ${IMG_ARCH}"
  if [ "$IMG_ARCH" != "$EXPECTED_ARCH" ]; then
    echo "ERROR: Image ${img} architecture (${IMG_ARCH}) != expected (${EXPECTED_ARCH}) — refusing emulated image." >&2
    exit 1
  fi
done

for ctr in "${CONTAINERS[@]}"; do
  IMG_REF="$(docker inspect --format '{{.Config.Image}}' "$ctr")"
  IMG_ID="$(docker inspect --format '{{.Image}}' "$ctr")"
  IMG_ARCH="$(docker image inspect --format '{{.Architecture}}' "$IMG_ID")"
  echo "CONTAINER_ARCH ${ctr} (${IMG_REF}) -> ${IMG_ARCH}"
  if [ "$IMG_ARCH" != "$EXPECTED_ARCH" ]; then
    echo "ERROR: Container ${ctr} (${IMG_REF}) architecture (${IMG_ARCH}) != expected (${EXPECTED_ARCH})." >&2
    exit 1
  fi
done

if [ "${#MANIFEST_DUAL[@]}" -gt 0 ]; then
  for img in "${MANIFEST_DUAL[@]}"; do
    MANIFEST_JSON="$(docker manifest inspect "$img")"
    python3 - "$img" "$MANIFEST_JSON" <<'PY'
import json, sys
img, raw = sys.argv[1], sys.argv[2]
doc = json.loads(raw)
plats = sorted(
    {
        f"{m['platform']['os']}/{m['platform']['architecture']}"
        for m in doc.get("manifests", [])
        if isinstance(m, dict) and isinstance(m.get("platform"), dict) and m["platform"].get("architecture") != "unknown"
    }
)
if not plats and doc.get("architecture"):
    plats = [f"{doc.get('os', 'linux')}/{doc['architecture']}"]
print(f"MANIFEST_PLATFORMS {img} -> {plats}")
missing = [p for p in ("linux/amd64", "linux/arm64") if p not in plats]
if missing:
    raise SystemExit(f"UNSUPPORTED_ARCH: {img} missing {missing} (available: {plats})")
PY
  done
fi

echo "NATIVE_ARCH_VERIFIED arch=${EXPECTED_ARCH} uname=${ACTUAL_UNAME}"
