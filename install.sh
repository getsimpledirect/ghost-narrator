#!/usr/bin/env bash
# MIT License
#
# Copyright (c) 2026 Ayush Naik
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
# install.sh — Vinci Narrator private standalone installer.

set -u

usage() {
    cat <<'HELP'
Usage: ./install.sh [--standalone] [--env-file PATH] [--wait-timeout SECONDS]
                    [--configure-only | --stop | --restart | --status]
       ./install.sh --legacy

Standalone starts a private Narrator on Linux with an NVIDIA CUDA GPU.
It is non-interactive. Default configuration is .env.standalone in this repo.
--configure-only prepares credentials and configuration without Docker.
HELP
}

fail() {
    local status="$1"
    shift
    printf 'Vinci Narrator: %s\n' "$*" >&2
    exit "$status"
}

root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)" || exit 3
case "${1:-}" in
    --legacy)
        [ "$#" -eq 1 ] || fail 2 'Use --legacy by itself.'
        exec bash "$root/scripts/install-ghost.sh"
        ;;
esac

env_file="$root/.env.standalone"
wait_timeout=1800
action=start
while [ "$#" -gt 0 ]; do
    case "$1" in
        --standalone) shift ;;
        --env-file|--wait-timeout)
            [ "$#" -ge 2 ] && [ -n "$2" ] && [[ "$2" != --* ]] || fail 2 "Supply a value for $1."
            if [ "$1" = --env-file ]; then
                case "$2" in
                    /*) env_file="$2" ;;
                    *) env_file="$PWD/$2" ;;
                esac
            else
                [[ "$2" =~ ^[1-9][0-9]{0,5}$ ]] || fail 2 'Use a positive readiness timeout in seconds.'
                wait_timeout="$2"
            fi
            shift 2
            ;;
        --configure-only|--stop|--restart|--status)
            [ "$action" = start ] || fail 2 'Choose one lifecycle action.'
            action="${1#--}"
            shift
            ;;
        --help|-h) usage; exit 0 ;;
        *) fail 2 'Unknown option. Run ./install.sh --help.' ;;
    esac
done

# Compose interprets this file as dotenv, never as shell code. Restrict the
# credentials to literal URL-safe characters for Redis and HTTP use.
valid_credentials() {
    awk '
      /^NARRATOR_(REDIS_PASSWORD|TTS_API_KEY)=/ {
        count = split($0, pair, "=")
        seen[pair[1]]++
        if (pair[2] !~ /^[A-Za-z0-9_-]+$/ || length(pair[2]) < 32 || length(pair[2]) > 128 || count != 2)
            invalid = 1
      }
      END {
        exit(invalid || seen["NARRATOR_REDIS_PASSWORD"] != 1 || seen["NARRATOR_TTS_API_KEY"] != 1)
      }
    ' "$env_file"
}

case "$env_file" in
    */.env) fail 3 'Choose a standalone environment file. .env belongs to the legacy stack.' ;;
esac

if [ ! -e "$env_file" ] && [ ! -L "$env_file" ]; then
    case "$action" in
        start|configure-only) ;;
        *) fail 3 'Configuration is missing. Run ./install.sh --configure-only.' ;;
    esac
    umask 077
    staging="$(mktemp "$env_file.tmp.XXXXXXXX")" || fail 3 'Use an existing writable directory for --env-file.'
    trap 'rm -f -- "$staging"' EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    api_key="$(openssl rand -hex 32)" && redis_password="$(openssl rand -hex 32)" ||
        fail 3 'Install OpenSSL to generate credentials.'
    {
        sed -e '/^NARRATOR_REDIS_PASSWORD=/d' -e '/^NARRATOR_TTS_API_KEY=/d' "$root/.env.standalone.example" &&
        printf '\nNARRATOR_REDIS_PASSWORD=%s\nNARRATOR_TTS_API_KEY=%s\n' "$redis_password" "$api_key"
    } > "$staging" || fail 3 'Could not write the standalone configuration.'
    # Link the complete file into place without truncating another installer's file.
    if ln "$staging" "$env_file" 2>/dev/null; then
        printf 'Created private configuration at %s\n' "$env_file"
    fi
fi

[ -f "$env_file" ] && [ ! -L "$env_file" ] && valid_credentials ||
    fail 3 'Use one literal assignment per credential with 32–128 letters, digits, underscores or hyphens in the standalone environment file.'
[ "$action" != configure-only ] || exit 0

command -v docker >/dev/null && docker compose version >/dev/null 2>&1 ||
    fail 3 'Install Docker Engine and the Docker Compose plugin.'
docker_server="$(docker version --format '{{.Server.Version}}' 2>/dev/null)" ||
    fail 3 'Connect to the authorized Docker Engine.'
docker_major="${docker_server%%.*}"
[[ "$docker_major" =~ ^[0-9]+$ ]] && [ "$docker_major" -ge 28 ] ||
    fail 3 'Use Docker Engine 28 or newer for loopback port isolation.'
platform="$(docker info --format '{{.OSType}}/{{.Architecture}}')" ||
    fail 3 'Could not determine the Docker server platform.'
case "$platform" in
    linux/x86_64|linux/amd64) ;;
    *) fail 3 'The standalone server image requires an amd64 Linux Docker host with NVIDIA Container Toolkit.' ;;
esac

cd "$root" || exit 3
# Keep the selected file authoritative for credentials and project identity.
unset COMPOSE_PROJECT_NAME NARRATOR_REDIS_PASSWORD NARRATOR_TTS_API_KEY
compose=(docker compose --env-file "$env_file" -f docker-compose.standalone.yml)
"${compose[@]}" config --quiet || fail 3 'Correct the standalone Compose configuration.'
case "$action" in
    status) "${compose[@]}" ps || fail 4 'Inspect Docker service status.' ;;
    stop) "${compose[@]}" stop || fail 4 'Inspect Docker service shutdown.' ;;
    restart)
        "${compose[@]}" stop || fail 4 'Inspect Docker service shutdown.'
        "${compose[@]}" up --build --wait --wait-timeout "$wait_timeout" ||
            fail 4 'Check the standalone Compose logs and GPU access before retrying.'
        ;;
    start)
        "${compose[@]}" up --build --wait --wait-timeout "$wait_timeout" ||
            fail 4 'Check the standalone Compose logs and GPU access before retrying.'
        ;;
esac
