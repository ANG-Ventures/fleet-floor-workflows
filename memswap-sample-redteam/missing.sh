#!/bin/bash
docker run -d --name box --network none --cpus 4 --memory 16g --pids-limit 2048 img
