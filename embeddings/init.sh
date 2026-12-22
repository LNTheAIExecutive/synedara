#!/bin/sh
# Embeddings init step (guide §4), run inside the embeddings container by the installer:
#   docker exec -e SYNEDARA_EMBEDDINGS_MODEL=... -e SYNEDARA_EMBEDDINGS_MODEL_DIGEST=... \
#     -e SYNEDARA_EMBEDDINGS_CPUS=... synedara-embeddings sh /opt/synedara-embeddings/init.sh
# 1. pull the model; 2. refuse it unless its weights blob matches the pinned digest;
# 3. apply num_thread = the container's CPU limit on the same model name.
# Prints the weights digest it saw on the last line ("weights sha256:<hex>").
set -eu

model="${SYNEDARA_EMBEDDINGS_MODEL:?}"
pin="${SYNEDARA_EMBEDDINGS_MODEL_DIGEST:?}"
threads="${SYNEDARA_EMBEDDINGS_CPUS:?}"

case "$threads" in
  *[!0-9.]* | "") echo "init: SYNEDARA_EMBEDDINGS_CPUS must be a number, got '$threads'" >&2; exit 2 ;;
esac
# Ollama takes a whole thread count; a fractional CPU limit rounds down, minimum 1.
threads="${threads%%.*}"
[ "$threads" -ge 1 ] 2>/dev/null || threads=1

weights_digest() {
  # The FROM line of the model's own Modelfile names its weights blob:
  #   FROM /root/.ollama/models/blobs/sha256-<hex>
  ollama show --modelfile "$1" | sed -n 's|^FROM .*/blobs/sha256-\([0-9a-f]\{64\}\)$|sha256:\1|p' | head -n 1
}

ollama pull "$model" >/dev/null
seen="$(weights_digest "$model")"
if [ -z "$seen" ]; then
  echo "init: cannot read the weights digest of $model" >&2
  exit 1
fi
if [ "$pin" = "UNRESOLVED" ]; then
  echo "init: no weights digest pinned for $model (images.env); refusing to continue" >&2
  echo "weights $seen"
  exit 3
fi
if [ "$seen" != "$pin" ]; then
  echo "init: $model weights $seen do not match the pin $pin" >&2
  exit 1
fi

modelfile="$(mktemp)"
trap 'rm -f "$modelfile"' EXIT
sed -e '/^#/d' \
    -e "s|\${SYNEDARA_EMBEDDINGS_MODEL}|$model|" \
    -e "s|\${SYNEDARA_EMBEDDINGS_CPUS}|$threads|" \
    "$(dirname "$0")/Modelfile.tmpl" > "$modelfile"
ollama create "$model" -f "$modelfile" >/dev/null

after="$(weights_digest "$model")"
if [ "$after" != "$pin" ]; then
  echo "init: weights changed while applying num_thread ($after)" >&2
  exit 1
fi
echo "weights $after"
