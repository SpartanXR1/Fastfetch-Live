#!/usr/bin/env bash
set -euo pipefail

# Uso:
#   ./flatpak/publish-release.sh 0.0.8 "Notas de cambios..."
#   ./flatpak/publish-release.sh 0.0.8 --notes-file /tmp/notas.md
#
# Publica el release versionado en GitHub (no sube fastfetchlive_oficial.flatpak).
# Requiere: gh autenticado.

REPO="SpartanXR1/Fastfetch-Live"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if [ $# -lt 2 ]; then
  echo "Uso: $0 <version> <notas... | --notes-file archivo.md>" >&2
  exit 1
fi

VER="$1"; shift
TAG="v$VER"
ASSET="flatpak/fastfetchlive-${VER}.flatpak"

if [ ! -f "$ASSET" ]; then
  echo "No existe asset versionado: $ASSET" >&2
  exit 1
fi

if ! command -v gh >/dev/null 2>&1; then
  echo "Falta gh (GitHub CLI). Instala y autentica: gh auth login" >&2
  exit 1
fi

NOTES_FILE=""
if [ "${1:-}" = "--notes-file" ]; then
  NOTES_FILE="${2:-}"
  [ -f "$NOTES_FILE" ] || { echo "No existe notas: $NOTES_FILE" >&2; exit 1; }
else
  NOTES_FILE="$(mktemp /tmp/fflive-release-notes.XXXXXX.md)"
  printf '%s\n' "$*" > "$NOTES_FILE"
fi

if gh release view "$TAG" --repo "$REPO" >/dev/null 2>&1; then
  echo "Release $TAG ya existe; actualizando asset/notas..."
  gh release upload "$TAG" "$ASSET" --repo "$REPO" --clobber
  gh release edit "$TAG" --repo "$REPO" --title "Fastfetch Live $TAG" --notes-file "$NOTES_FILE"
else
  echo "Creando release $TAG..."
  gh release create "$TAG" "$ASSET" --repo "$REPO" --title "Fastfetch Live $TAG" --notes-file "$NOTES_FILE"
fi

echo "OK: https://github.com/$REPO/releases/tag/$TAG"
