#!/usr/bin/env bash
# Download the five first shards, dev judgments and static embedding model.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "${1:?Expected corpus directory}"
cd "$1"
fetch() {
    if [[ ! -f "$2" ]]; then
        curl --retry 3 --fail --location --silent --show-error "$1" -o "$2.part"
        mv "$2.part" "$2"
    fi
}
base=https://huggingface.co/datasets/miracl
corpus="$base/miracl-corpus/resolve/d921ec7e349ce0d28daf30b2da9da5ee698bef0d"
labels="$base/miracl/resolve/5be20db9509754dadad47689368639fcec739c00"
model=https://huggingface.co/sentence-transformers/static-similarity-mrl-multilingual-v1
for lang in en ja ko ru zh; do
    fetch "$corpus/miracl-corpus-v1.0-$lang/docs-0.jsonl.gz" "$lang.gz"
    for kind in topics qrels; do
        fetch "$labels/miracl-v1.0-$lang/$kind/$kind.miracl-v1.0-$lang-dev.tsv" "$lang.$kind"
    done
done
for f in tokenizer.json model.safetensors; do
    fetch "$model/resolve/b68f4122911bcffcd6e1f695f2d99cd6788972d8/0_StaticEmbedding/$f" "$f"
done
shasum -a 256 -c "$here/miracl.sha256"
