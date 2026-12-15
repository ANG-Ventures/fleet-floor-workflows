#!/bin/bash
# --memory 16g alone would let the container swap (prose, not code: ignored)
MEM=16g
docker run -d --name box --memory "$MEM" --memory-swap "$MEM" --cpus 4 img
docker create -m 2g --memory-swap=2048m img
podman run --rm -m 512m --memory-swap 512m img python -m http.server
curl -s -m 8 https://example.com
install -m 0750 -d /tmp/x
