#!/usr/bin/env bash
# Secrets stay in this process environment, never in an .env file or argv.
set +x
set +v
set -Eeuo pipefail
umask 077

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
export COMPOSE_DISABLE_ENV_FILE=1
COMPOSE=(docker compose --project-directory "$ROOT_DIR" --env-file /dev/null -f "$ROOT_DIR/compose.yaml")

cleanup() { unset IMAP_PASSWORD CONTROL_PLANE_API_KEY; }
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

fail() { printf 'Fehler: %s\n' "$1" >&2; exit 1; }

usage() {
    cat <<'HELP'
Aufruf: ./install.sh [install|status|logs|stop|restart|help]

  install   Parameter abfragen, bauen, Tunnel prüfen und per Compose starten.
            Standard; auch für Updates und Konfigurationsänderungen verwenden.
  status    Compose-Status anzeigen.
  logs      Letzte 100 Logzeilen anzeigen (vor Weitergabe lokal prüfen).
  stop      Vorhandenen Container stoppen.
  restart   Vorhandenen Container mit seiner bisherigen Konfiguration neu starten.

Keine Secret-Datei wird angelegt. Beim erneuten Installieren werden die Werte
erneut abgefragt; vorhandene Prozessvariablen können mit Enter übernommen werden.
Docker speichert die Container-Umgebung in seinen administrativ lesbaren Metadaten.
HELP
}

ask() {
    local name="$1" label="$2" default="${!1:-${3:-}}" value
    while true; do
        if [[ -n "$default" ]]; then
            printf '%s [%s]: ' "$label" "$default" >&2
        else
            printf '%s: ' "$label" >&2
        fi
        IFS= read -r value || fail 'Eingabe abgebrochen.'
        value="${value:-$default}"
        if [[ -n "$value" && ! "$value" =~ [[:cntrl:]] ]]; then
            printf -v "$name" '%s' "$value"
            export "${name?}"
            return
        fi
        printf 'Bitte einen nicht leeren Wert ohne Steuerzeichen eingeben.\n' >&2
    done
}

ask_secret() {
    local name="$1" label="$2" value
    while true; do
        printf '%s' "$label" >&2
        if [[ -n "${!name:-}" ]]; then
            printf ' [Enter: vorhandenen Umgebungswert behalten]' >&2
        fi
        printf ': ' >&2
        IFS= read -r -s value || fail 'Eingabe abgebrochen.'
        printf '\n' >&2
        value="${value:-${!name:-}}"
        if [[ -n "$value" && ! "$value" =~ [[:cntrl:]] ]]; then
            printf -v "$name" '%s' "$value"
            export "${name?}"
            return
        fi
        printf 'Ein nicht leerer Wert ohne Steuerzeichen ist erforderlich.\n' >&2
    done
}

ask_number() {
    local name="$1" label="$2" default="$3" maximum="$4" value
    while true; do
        ask "$name" "$label" "$default"
        value="${!name}"
        if [[ "$value" =~ ^[0-9]{1,5}$ ]] && (( 10#$value >= 1 && 10#$value <= maximum )); then
            printf -v "$name" '%d' "$((10#$value))"
            return
        fi
        printf 'Bitte eine ganze Zahl zwischen 1 und %s eingeben.\n' "$maximum" >&2
        unset "$name"
    done
}

# These placeholders are ONLY for commands that operate on existing containers.
# Compose validates mandatory variables even for ps/logs/stop/restart. None of
# these commands creates or reconfigures a container.
existing_container_environment() {
    export CONTROL_PLANE_API_KEY=unused CONTROL_PLANE_TUNNEL_ID=unused
    export IMAP_HOST=unused IMAP_USERNAME=unused IMAP_PASSWORD=unused
    export IMAP_PORT=993 IMAP_TIMEOUT=20
}

(( $# <= 1 )) || { usage >&2; exit 2; }
action="${1:-install}"
case "$action" in
    help|-h|--help) usage; exit 0 ;;
    install|status|logs|stop|restart) ;;
    *) usage >&2; exit 2 ;;
esac

command -v docker >/dev/null 2>&1 || fail 'Docker fehlt. Docker Engine und Compose v2 installieren.'
docker compose version >/dev/null 2>&1 || fail 'Docker Compose fehlt. Compose v2 installieren.'
docker info >/dev/null 2>&1 || fail 'Docker ist nicht erreichbar. Dienst und Benutzerberechtigungen prüfen.'

case "$action" in
    status|logs|stop|restart)
        existing_container_environment
        case "$action" in
            status) "${COMPOSE[@]}" ps ;;
            logs) "${COMPOSE[@]}" logs --tail=100 imap-mcp ;;
            stop) "${COMPOSE[@]}" stop imap-mcp ;;
            restart)
                "${COMPOSE[@]}" restart imap-mcp
                printf 'Neustart angefordert. Bereitschaft mit ./install.sh status prüfen.\n'
                ;;
        esac
        exit 0
        ;;
esac

printf 'IMAP MCP installieren / aktualisieren\n'
printf 'Zugangsdaten werden nicht in Dateien gespeichert. Keine Admin-API-Keys verwenden.\n'
while true; do
    ask IMAP_HOST 'IMAP-Hostname (ohne https:// oder Port)'
    if [[ ! "$IMAP_HOST" =~ [[:space:]/] && ${#IMAP_HOST} -le 253 ]]; then
        break
    fi
    printf 'Bitte einen Hostnamen ohne Leerzeichen oder URL-Pfad eingeben.\n' >&2
    unset IMAP_HOST
done
ask_number IMAP_PORT 'IMAPS-Port' 993 65535
ask IMAP_USERNAME 'IMAP-Benutzername'
ask_secret IMAP_PASSWORD 'IMAP-App-Passwort'
ask_number IMAP_TIMEOUT 'IMAP-Timeout in Sekunden' 20 120
while true; do
    ask CONTROL_PLANE_TUNNEL_ID 'OpenAI-Tunnel-ID'
    if [[ "$CONTROL_PLANE_TUNNEL_ID" =~ ^tunnel_([a-z0-9]{4}_)?[a-z0-9]{32}$ ]]; then
        break
    fi
    printf 'Bitte die vollständige tunnel_...-ID aus den Platform-Tunneleinstellungen eingeben.\n' >&2
    unset CONTROL_PLANE_TUNNEL_ID
done
ask_secret CONTROL_PLANE_API_KEY 'OpenAI-Tunnel-Runtime-Key (Read + Use)'

printf '\nCompose-Konfiguration prüfen ...\n'
"${COMPOSE[@]}" config --quiet || fail 'Compose-Konfiguration ungültig.'
printf 'Container-Image bauen ...\n'
"${COMPOSE[@]}" build imap-mcp || fail 'Image-Build fehlgeschlagen; vorhandener Dienst wurde nicht neu gestartet.'
printf 'Tunnel und MCP-Verbindung prüfen ...\n'
"${COMPOSE[@]}" run --rm --no-deps imap-mcp doctor \
    --mcp.command 'python -m imap_mcp.server' \
    --health.listen-addr 127.0.0.1:8080 --explain \
    || fail 'Tunnel-Prüfung fehlgeschlagen. Tunnel-ID, Runtime-Key und Platform-/Workspace-Zuordnung prüfen.'
printf 'Container starten und auf Bereitschaft warten (maximal 180 Sekunden) ...\n'
"${COMPOSE[@]}" up --detach --wait --wait-timeout 180 imap-mcp \
    || fail 'Container wurde nicht rechtzeitig bereit. Mit ./install.sh status und ./install.sh logs prüfen.'
"${COMPOSE[@]}" ps
printf '\nContainer bereit. Jetzt den Tunnel in ChatGPT verbinden und list_folders testen.\n'
printf 'Verwaltung: ./install.sh status | logs | stop | restart\n'
printf 'Updates / neue Konfiguration: ./install.sh erneut ausführen.\n'
