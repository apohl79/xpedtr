#!/bin/sh
set -eu

if ! command -v uv >/dev/null 2>&1; then
    printf '%s\n' 'Xpedtr requires uv: https://docs.astral.sh/uv/getting-started/installation/' >&2
    exit 1
fi
if ! command -v git >/dev/null 2>&1; then
    printf '%s\n' 'Xpedtr requires Git to install from the repository.' >&2
    exit 1
fi

uv tool install --upgrade 'git+https://github.com/apohl79/xpedtr.git'
printf '%s\n' 'Xpedtr installed. Ensure the uv tool executable directory is on PATH.'
