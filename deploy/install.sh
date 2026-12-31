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
# Run it again in the same place to update to the latest release: your settings and data are kept,
# and the database is saved first, in ./majordome/backups. Two more words instead of `server`:
#     backup            save the database now
#     restore <file>    go back to a saved one; the current one is kept beside it
#
# Settings can come from the environment instead of a question: OPENROUTER_API_KEY (or another
# provider's), and for a server MAJORDOME_DOMAIN and INITIAL_ADMIN_EMAIL. MAJORDOME_DIR changes the
# folder; MAJORDOME_SKIP_BACKUP=true updates without saving the database.
set -eu

REPOSITORY="Misfits09/majordome"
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

# With or without quotes: people edit the file too.
value_of() { sed -n "s/^$1=//p" .env | tail -1 | sed "s/^'\(.*\)'\$/\1/; s/^\"\(.*\)\"\$/\1/"; }

# Where the Compose file comes from: the release .env pins, else the latest one published. A release is
# published once its images are, which the master branch does not wait for.
source_of_release() {
    if [ -n "${MAJORDOME_SOURCE:-}" ]; then printf '%s' "$MAJORDOME_SOURCE"; return; fi
    pinned=""
    [ ! -f .env ] || pinned="$(value_of MAJORDOME_VERSION)"
    case "$pinned" in
        [0-9]*.[0-9]*.[0-9]*) tag="v$pinned" ;;
        *)
            latest="$(curl -fsSL -o /dev/null -w '%{url_effective}' "https://github.com/$REPOSITORY/releases/latest")" || latest=""
            tag="${latest##*/}"
            case "$tag" in v[0-9]*) ;; *) return 1 ;; esac
            ;;
    esac
    printf 'https://raw.githubusercontent.com/%s/%s/deploy' "$REPOSITORY" "$tag"
}

owner_sql() { # database, statement
    docker compose exec -T postgres psql -qtA -v ON_ERROR_STOP=1 -U postgres -d "$1" -c "$2" </dev/null
}

save_database() {
    docker compose up -d --wait postgres </dev/null >/dev/null 2>&1 || return 1
    (umask 077 && mkdir -p backups)
    saved="backups/majordome-$(date +%Y%m%d-%H%M%S).dump"
    # Under its final name only once it is whole.
    if (umask 077 && docker compose exec -T postgres pg_dump -U postgres -d majordome --format=custom </dev/null >"$saved.part") && [ -s "$saved.part" ]; then
        mv "$saved.part" "$saved"
        say "Saved the database in $DIR/$saved"
    else
        rm -f "$saved.part"
        return 1
    fi
}

restore_database() { # file
    stamp="$(date +%Y%m%d_%H%M%S)"
    restored="majordome_restored_$stamp"
    kept="majordome_before_$stamp"
    docker compose up -d --wait postgres </dev/null >/dev/null 2>&1 || fail "The database does not start. See why with: cd $DIR && docker compose logs postgres"
    # Everything is done and checked in a database of its own, while the current one goes on.
    owner_sql postgres "CREATE DATABASE $restored" || fail "The database server refused a new database. Nothing was changed."
    if ! docker compose exec -T postgres pg_restore -U postgres -d "$restored" --no-owner --no-privileges --exit-on-error <"$1" ||
        ! docker compose run --rm -T --no-deps --entrypoint python backend scripts/finish_restore.py "$restored" </dev/null; then
        owner_sql postgres "DROP DATABASE $restored WITH (FORCE)" || true
        fail "$1 was not restored (see above). Nothing was changed."
    fi
    docker compose stop backend </dev/null
    # One transaction: there is a database named majordome at any time.
    if ! owner_sql postgres "ALTER DATABASE majordome RENAME TO $kept; ALTER DATABASE $restored RENAME TO majordome"; then
        owner_sql postgres "DROP DATABASE $restored WITH (FORCE)" || true
        docker compose up -d --wait </dev/null || true
        fail "The current database is in use by another program. Nothing was changed."
    fi
    say "Restored $1. What was there before is kept in the database $kept; once you no longer need it:"
    say "  cd $DIR && docker compose exec postgres dropdb -U postgres $kept"
}

# The Compose file bounds the logs of Docker's usual driver, and would take them away from another one
# that this machine sends them to: there, the services follow the machine.
keep_log_driver() { # file
    driver="$(docker info --format '{{.LoggingDriver}}' 2>/dev/null)" || driver=""
    case "$driver" in '' | json-file) return ;; esac
    sed '/^ *logging: \*logging$/d' "$1" >"$1.logs"
    mv "$1.logs" "$1"
    say "The logs go to this machine's own Docker log driver, $driver."
}

# The settings of .env that the previous Compose file did not pass to anything, and this one does.
newly_effective() { # previous file, new file
    grep -q 'env_file:' "$1" && return
    grep -q 'env_file:' "$2" || return 0
    sed -n 's/^\([A-Z][A-Z0-9_]*\)=..*/\1/p' .env | sort -u | while read -r name; do
        case "$name" in COMPOSE_* | DOCKER_*) [ "$name" = DOCKER_SNAPSHOT_VOLUME ] || continue ;; esac
        grep -qE "\\$\{${name}[:}-]|^ *$name:" "$1" && continue
        # Computed by the new file, whatever .env says.
        grep -qE "^ *$name:" "$2" && ! grep -qE "\\$\{${name}[:}-]" "$2" && continue
        case "$(value_of "$name")" in '') ;; *) printf ' %s' "$name" ;; esac
    done
}

case "$MODE" in
    try) file=docker-compose.yml ;;
    server) file=docker-compose.prod.yml ;;
    backup | restore) ;;
    *) fail "Unknown choice '$MODE': use 'server', 'backup', 'restore <file>', or nothing to try it on this machine." ;;
esac

check_docker
if [ "$MODE" = backup ] || [ "$MODE" = restore ]; then
    dump="${2:-}"
    [ "$MODE" = backup ] || [ -n "$dump" ] || fail "Which file? restore backups/<name>.dump"
    # As seen from here, or from the folder of the installation.
    [ ! -f "$dump" ] || dump="$(cd "$(dirname "$dump")" && pwd)/$(basename "$dump")"
    [ -f "$DIR/docker-compose.yml" ] || fail "There is no installation in $DIR. Set MAJORDOME_DIR to its folder."
    cd "$DIR"
    if [ "$MODE" = backup ]; then
        save_database || fail "The database could not be saved. See why with: cd $DIR && docker compose logs postgres"
        say "Keep a copy elsewhere, with $DIR/.env: its ENCRYPTION_MASTER_KEY opens the stored secrets."
        say "Uploaded files are not in it: they are in the volume attachments_data, or in your bucket."
        exit 0
    fi
    [ -f "$dump" ] || fail "No such file: $dump"
    restore_database "$dump"
    docker compose up -d --wait </dev/null || fail "It did not start. See why with: cd $DIR && docker compose logs"
    exit 0
fi
mkdir -p "$DIR"
cd "$DIR"
if [ -f .mode ] && [ "$(cat .mode)" != "$MODE" ]; then
    fail "$DIR already holds a '$(cat .mode)' install. Set MAJORDOME_DIR to another folder."
fi

SOURCE="$(source_of_release)" || fail "Could not find the latest release. Try again, or write MAJORDOME_VERSION=<release> in $DIR/.env (see https://github.com/$REPOSITORY/releases)."
say "Downloading $file from $SOURCE..."
curl -fsSL "$SOURCE/$file" -o docker-compose.yml.new || fail "Could not download $SOURCE/$file"
keep_log_driver docker-compose.yml.new
if [ -f docker-compose.yml ] && [ -f .env ]; then
    # With the file that runs it now: a failure here leaves the installation as it was.
    if [ "${MAJORDOME_SKIP_BACKUP:-}" != true ] && ! save_database; then
        rm -f docker-compose.yml.new
        fail "The database could not be saved, so nothing was updated. See why with: cd $DIR && docker compose logs postgres (MAJORDOME_SKIP_BACKUP=true updates without)."
    fi
    names="$(newly_effective docker-compose.yml docker-compose.yml.new)"
    if [ -n "$names" ]; then
        say "These settings of $DIR/.env had no effect until now, and take effect with this update:"
        say " $names"
        say "Remove those you do not want, then: cd $DIR && docker compose up -d"
    fi
fi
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
say "  Update it: run this again"
say "  Stop it:   cd $DIR && docker compose down"
say "  Remove it: cd $DIR && docker compose down -v   (deletes your conversations)"
