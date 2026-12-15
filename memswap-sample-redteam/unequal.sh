#!/bin/bash
docker run -d \
  --memory=1g \
  --memory-swap=2g img
docker create -m 512m --memory-swap -1 img
