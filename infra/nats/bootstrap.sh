#!/bin/sh
# Create each stream in streams/*.json, or bring an existing one in line with its file.
# Safe to run again: an unchanged stream is left as it is.
set -eu

for config in /topology/streams/*.json; do
  stream=$(basename "$config" .json)
  if nats stream info "$stream" >/dev/null 2>&1; then
    nats stream edit "$stream" --config "$config" --force >/dev/null
    echo "stream $stream: up to date"
  else
    nats stream add "$stream" --config "$config" >/dev/null
    echo "stream $stream: created"
  fi
done
