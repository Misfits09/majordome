#!/bin/sh
# Majordome in one command. Needs Docker with Compose 2.24 or later; writes ./majordome and
# nothing else.
#
#   Try it on your machine:
#     curl -fsSL https://raw.githubusercontent.com/Misfits09/majordome/master/deploy/install.sh | sh
#
#   Run it for a team, on a server whose ports 80 and 443 are open:
#     curl -fsSL https://raw.githubusercontent.com/Misfits09/majordome/master/deploy/install.sh | sh -s -- server
#
# Run it again in the same place to update: your settings and data are kept. Settings can come from
# the environment instead of a question: OPENROUTER_API_KEY (or another provider's), and for a
# server MAJORDOME_DOMAIN and INITIAL_ADMIN_EMAIL. MAJORDOME_DIR changes the folder.
set -eu

SOURCE="${MAJORDOME_SOURCE:-https://raw.githubusercontent.com/Misfits09/majordome/master/deploy}"
DIR="${MAJORDOME_DIR:-majordome}"
MODE="${1:-try}"
PROVIDERS="OPENROUTER_API_KEY ANTHROPIC_API_KEY OPENAI_API_KEY GEMINI_API_KEY DEEPSEEK_API_KEY"

say() { printf '%s\n' "$*"; }
fail() { printf '\nError: %s\n' "$*" >&2; exit 1; }

# The script itself is standard input when piped, so questions go to the terminal. Without one
# (CI, a provisioning tool) the answer is empty.
ask() { # prompt, [hidden]
    answer=""
    if ! (: </dev/tty) 2>/dev/null; then return; fi
    printf '%s' "$1" >/dev/tty
    if [ "${2:-}" = hidden ]; then
        stty -echo </dev/tty
        trap 'stty echo </dev/tty; exit 130' INT TERM
        read -r answer </dev/tty || true
        stty echo </dev/tty
        trap - INT TERM
        printf '\n' >/dev/tty
    else
        read -r answer </dev/tty || true
    fi
}

secret() { od -An -N"${1:-32}" -tx1 /dev/urandom | tr -d ' \n'; }

# Writes NAME='value' for Compose, which then expands nothing in it.
setting() {
    case "$2" in *"'"*) fail "$1 may not contain a single quote." ;; esac
    printf "%s='%s'\n" "$1" "$2" >>.env
}

check_docker() {
    command -v docker >/dev/null 2>&1 || fail "Docker is not installed: https://docs.docker.com/get-docker/"
    docker info >/dev/null 2>&1 || fail "Docker is installed but not running, or you may not use it. Start it and run this again."
    version="$(docker compose version --short 2>/dev/null | sed 's/^v//')" || version=""
    major="${version%%.*}"
    rest="${version#*.}"
    minor="${rest%%.*}"
    case "$major$minor" in '' | *[!0-9]*) fail "Docker Compose is missing: https://docs.docker.com/compose/install/" ;; esac
    if [ "$major" -lt 2 ] || { [ "$major" -eq 2 ] && [ "$minor" -lt 24 ]; }; then
        fail "Docker Compose $version is too old: 2.24 or later is needed."
    fi
}

add_model_key() {
    found=""
    for name in $PROVIDERS; do
        eval "value=\${$name:-}"
        [ -n "$value" ] || continue
        setting "$name" "$value"
        found="$name"
    done
    [ -z "$found" ] || { say "Using $found from your environment."; return; }
    ask "Your model key (OpenRouter, Anthropic, OpenAI or Gemini; Enter to add it later): " hidden
    case "$answer" in
        '') say "No key yet: add one later in Settings > Models & keys." ;;
        sk-or-*) setting OPENROUTER_API_KEY "$answer" ;;
        sk-ant-*) setting ANTHROPIC_API_KEY "$answer" ;;
        sk-*) setting OPENAI_API_KEY "$answer" ;;
        AIza*) setting GEMINI_API_KEY "$answer" ;;
        *) say "That key's provider is not recognised: add it in Settings > Models & keys." ;;
    esac
}

new_trial() {
    add_model_key
    # Another trial on this machine, or any program, may hold the usual port.
    setting MAJORDOME_PORT "${MAJORDOME_PORT:-7070}"
}

new_server() {
    domain="${MAJORDOME_DOMAIN:-}"
    [ -n "$domain" ] || { ask "Host name people will open (agents.example.com): "; domain="$answer"; }
    case "$domain" in '' | *[!A-Za-z0-9.-]*) fail "Give a host name without https://, for example agents.example.com (MAJORDOME_DOMAIN)." ;; esac
    email="${INITIAL_ADMIN_EMAIL:-}"
    [ -n "$email" ] || { ask "Your e-mail, the first administrator: "; email="$answer"; }
    case "$email" in *@*) ;; *) fail "An e-mail address is needed for the first administrator (INITIAL_ADMIN_EMAIL)." ;; esac
    setting MAJORDOME_DOMAIN "$domain"
    setting INITIAL_ADMIN_EMAIL "$email"
    setting INITIAL_ADMIN_PASSWORD "$(secret 12)"
    setting POSTGRES_PASSWORD "$(secret 24)"
    setting MAJORDOME_APP_DB_PASSWORD "$(secret 24)"
    setting ENCRYPTION_MASTER_KEY "$(secret)"
    setting SESSION_SECRET "$(secret)"
    setting MCP_RUNNER_TOKEN "$(secret 24)"
    add_model_key
}

value_of() { sed -n "s/^$1='\(.*\)'\$/\1/p" .env | tail -1; }

case "$MODE" in
    try) file=docker-compose.yml ;;
    server) file=docker-compose.prod.yml ;;
    *) fail "Unknown choice '$MODE': use 'server', or nothing to try it on this machine." ;;
esac

check_docker
mkdir -p "$DIR"
cd "$DIR"
if [ -f .mode ] && [ "$(cat .mode)" != "$MODE" ]; then
    fail "$DIR already holds a '$(cat .mode)' install. Set MAJORDOME_DIR to another folder."
fi

say "Downloading $file..."
curl -fsSL "$SOURCE/$file" -o docker-compose.yml.new || fail "Could not download $SOURCE/$file"
mv docker-compose.yml.new docker-compose.yml
fresh=""
if [ ! -f .env ]; then
    fresh=yes
    trap 'rm -f .env' EXIT
    (umask 077 && : >.env)
    "new_$([ "$MODE" = try ] && echo trial || echo server)"
    trap - EXIT
fi
printf '%s\n' "$MODE" >.mode

say "Starting Majordome. The first time downloads about 3 GB..."
docker compose up -d --wait || fail "It did not start. See why with: cd $DIR && docker compose logs"

if [ "$MODE" = try ]; then
    url="http://localhost:$(value_of MAJORDOME_PORT)"
else
    url="https://$(value_of MAJORDOME_DOMAIN)"
fi
say ""
say "Majordome is ready: $url"
if [ "$MODE" = server ] && [ -n "$fresh" ]; then
    say "  Sign in as $(value_of INITIAL_ADMIN_EMAIL) with the password $(value_of INITIAL_ADMIN_PASSWORD)"
    say "  and change it. Keep a copy of $DIR/.env: without ENCRYPTION_MASTER_KEY, stored keys are lost."
fi
say ""
say "  Stop it:   cd $DIR && docker compose down"
say "  Remove it: cd $DIR && docker compose down -v   (deletes your conversations)"
