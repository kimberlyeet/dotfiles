#!/usr/bin/env bash

SCRIPT="$(dirname "$(realpath "$0")")/notify.ps1"

powershell.exe \
    -NoProfile \
    -NonInteractive \
    -ExecutionPolicy Bypass \
    -File "$(wslpath -w "$SCRIPT")" \
    -Title "Claude Code - $(basename "$PWD")" \
    -Message "$1"
