#!/usr/bin/env bash
# Builda e publica a imagem no Docker Hub (cybernetus/agy-gateway-ng),
# tageada com a versão de main.py (__version__) e :latest.
set -euo pipefail

cd "$(dirname "$0")"

IMAGE="cybernetus/agy-gateway-ng"
VERSION=$(grep -oP '__version__ = "\K[^"]+' main.py)

if [ -z "$VERSION" ]; then
    echo "erro: não consegui extrair __version__ de main.py" >&2
    exit 1
fi

echo "==> build ${IMAGE}:${VERSION}"
# --pull + AGY_CACHE_BUST: sem isso a camada do instalador do agy vem do cache
# e a imagem sai com um agy velho.
docker build --pull --build-arg AGY_CACHE_BUST="$(date +%s)" \
    -t "${IMAGE}:${VERSION}" -t "${IMAGE}:latest" .

AGY_VERSION=$(docker run --rm --entrypoint agy "${IMAGE}:${VERSION}" --version | tail -n1)
echo "==> agy na imagem: ${AGY_VERSION}"

echo "==> push ${IMAGE}:${VERSION}"
docker push "${IMAGE}:${VERSION}"

echo "==> push ${IMAGE}:latest"
docker push "${IMAGE}:latest"

echo "==> ok: ${IMAGE}:${VERSION} (e :latest) publicado — agy ${AGY_VERSION}"
