#!/bin/sh
set -eu

cd "$(dirname "$0")"
go test -v ./...
GOOS=windows GOARCH=amd64 go build -trimpath -ldflags="-s -w -H=windowsgui" -o jb-ide-win-bridge.exe .
