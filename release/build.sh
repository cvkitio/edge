#!/usr/bin/env bash
# Build and test every cvkit-detect release artefact on our own machines, from the Linux build host. No
# GitHub-hosted runners.
#
#   release/build.sh                     all targets: build, test, SHA256SUMS
#   release/build.sh docker deb          only these targets
#   STAGE=build release/build.sh ...     build only (STAGE=test: test what's already in dist/)
#   release/build.sh --draft             afterwards, upload dist/<version> to a DRAFT GitHub release
#
#   target    built on                          tested on
#   docker    build host buildx (arm64: QEMU)   build host Docker: demo video -> event on the container's NATS
#   deb       build host, arm64 container       arm64 trixie container (no Hailo; ONNX backend) + lintian
#   windows   build host container (cross)      a Windows VM over ssh ($WIN_HOST): unzip, cvkit.cmd, smoke, demo
#   macos     a Mac via mac-ci                  the same Mac job: untar, ./cvkit, smoke, demo
#
# The macOS job builds the commit on GitHub, so push the branch first. Output: dist/<version>/ with the
# artefacts, SHA256SUMS and logs/. Downloads are pinned in release/pins.env and release/requirements/.
set -euo pipefail
. "$(dirname "$0")/lib.sh"
DRAFT=0
TARGETS=()
for a in "$@"; do
  case $a in --draft) DRAFT=1;; docker|deb|windows|macos) TARGETS+=("$a");; *) echo "unknown: $a"; exit 2;; esac
done
[ ${#TARGETS[@]} -gt 0 ] || TARGETS=(docker deb windows macos)
STAGE="${STAGE:-all}"
say "cvkit-detect $VERSION: ${TARGETS[*]} ($STAGE) -> $OUT"
declare -A RESULT
for t in "${TARGETS[@]}"; do
  start=$(date +%s)
  if [ "$t" = macos ]; then
    bash "$REPO/release/targets/macos.sh" > >(tee "$LOGS/$t.txt") 2>&1 && RESULT[$t]=pass || RESULT[$t]=FAIL
  else
    bash "$REPO/release/targets/$t.sh" "$STAGE" > >(tee "$LOGS/$t.txt") 2>&1 && RESULT[$t]=pass || RESULT[$t]=FAIL
  fi
  RESULT[$t]="${RESULT[$t]} ($(( ($(date +%s) - start) / 60 )) min)"
done

say "checksums"
( cd "$OUT" && rm -f SHA256SUMS && shopt -s nullglob && files=(*.tar.gz *.zip *.deb compose.yam[l]) &&
  if [ ${#files[@]} -gt 0 ]; then sha256sum -- "${files[@]}" > SHA256SUMS; cat SHA256SUMS; fi )
say "summary"
for t in "${TARGETS[@]}"; do printf '  %-8s %s\n' "$t" "${RESULT[$t]}"; done
ls -la "$OUT"

if [ "$DRAFT" = 1 ]; then
  for t in "${TARGETS[@]}"; do [[ ${RESULT[$t]} == pass* ]] || { echo "not uploading: $t failed"; exit 1; }; done
  say "draft release v$VERSION (not published)"
  gh release view "v$VERSION" -R cvkitio/edge >/dev/null 2>&1 \
    || gh release create "v$VERSION" -R cvkitio/edge --draft --target "$(git -C "$REPO" rev-parse HEAD)" \
         --title "cvkit-detect $VERSION (draft)" --notes-file "$REPO/release/RELEASE_NOTES.md"
  # gh never pushes a tag for a draft: the tag is created only when someone publishes it.
  (cd "$OUT" && shopt -s nullglob && gh release upload "v$VERSION" -R cvkitio/edge --clobber -- *.tar.gz *.zip *.deb compose.yam[l] SHA256SUMS)
fi
for t in "${TARGETS[@]}"; do [[ ${RESULT[$t]} == pass* ]] || exit 1; done
