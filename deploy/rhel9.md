# Docker auf RHEL 9 hinter einer FRITZ!Box

Der Tunnel-Client und der Python-IMAP-Server laufen in einem eigenen Container. Der Tunnel-Client startet den MCP-Server als lokalen stdio-Unterprozess. Bestehende Container bleiben unverändert. Kein Port wird auf dem Host veröffentlicht; die lokale Health-API bleibt im Container auf 127.0.0.1:8080.

Voraussetzungen: Docker Engine mit Compose v2 auf dem Zielhost, ausgehendes HTTPS zu api.openai.com:443 und ausgehendes IMAPS zum Mailprovider (normalerweise TCP 993). Keine FRITZ!Box-Portweiterleitung, kein DynDNS und kein öffentliches Zertifikat für den MCP-Server erforderlich. Für Build/Updates benötigt der Host zusätzlich Zugriff auf die Image-Registries und Python-Paketquellen. RHEL SELinux bleibt aktiviert; es werden keine Hostverzeichnisse eingebunden. Die Linux-Containerbasis ist Debian, der Host bleibt RHEL 9.

## 1. OpenAI-Zugriff zuerst prüfen

- [Platform-Tunneleinstellungen](https://platform.openai.com/settings/organization/tunnels) im gewünschten Platform-Konto öffnen. Erstellung benötigt **Tunnels Read + Manage**; späterer Betrieb und Auswahl in ChatGPT **Read + Use**.
- Tunnel dem richtigen ChatGPT-Team-/Business-Workspace zuordnen. Der ChatGPT-Tarif ersetzt keine Platform-Tunnelberechtigung. Falls die Funktion oder Zuordnung fehlt, muss der Platform-/Workspace-Administrator sie prüfen.
- Separaten eingeschränkten Runtime-API-Key für den Tunnel erstellen. Kein Admin-Key im Container. Tunnel-ID aufbewahren; Zugangsdaten ausschließlich lokal eingeben, nicht in diesen Chat senden.
- Dieses MVP verwendet genau ein IMAP-Konto. Zugriff auf das Plugin nur den dafür berechtigten Personen geben. Workspace-Mitgliedschaft allein soll keine Freigabe privater Mails bedeuten. Kein individueller Postfach-Login und keine Benutzertrennung im MCP-Server implementiert.

## 2. Projekt auf den Server übertragen und bauen

Aus C:\Repos\ImapMCP nur Dockerfile, .dockerignore, compose.yaml, pyproject.toml, requirements-tested.txt, src/, tests/ und die Dokumentation übertragen, beispielsweise nach ~/ImapMCP. Kein .venv, keine lokalen Konfigurationsdateien oder Secrets kopieren. Der Build braucht noch keine Zugangsdaten.

```bash
cd ~/ImapMCP
docker version
docker compose version
docker compose build imap-mcp
docker build --target test -t imap-mcp-test:local .
docker run --rm --network none --read-only --tmpfs /tmp:rw,nosuid,size=64m imap-mcp-test:local
```

Der Runtime-Build verwendet explizit den offiziellen Tunnel-Client v0.0.22. Die Python-Abhängigkeiten sind in requirements-tested.txt erfasst; die Python-Basis folgt dem 3.14-slim-Tag. Vor dauerhaftem produktivem Betrieb Updates kontrolliert prüfen und die freigegebenen Basisimages ggf. zusätzlich auf Digests festlegen. Docker unterstützt grundsätzlich Linux amd64 und arm64, lokal geprüft wird amd64; kein ARM-/RHEL-Test zugesichert.

## 3. Werte nur in der Shell setzen

In einer Bash-Sitzung auf dem Server, ohne Shell-Tracing (`set -x`), ausführen:

```bash
export IMAP_HOST='imap.example.com'
export IMAP_USERNAME='user@example.com'
export IMAP_PORT='993'
export IMAP_TIMEOUT='20'
export CONTROL_PLANE_TUNNEL_ID='tunnel_HIER_DIE_TATSAECHLICHE_ID'
read -rsp 'OpenAI Tunnel-Runtime-Key: ' CONTROL_PLANE_API_KEY
printf '\n'
export CONTROL_PLANE_API_KEY
read -rsp 'IMAP-App-Passwort: ' IMAP_PASSWORD
printf '\n'
export IMAP_PASSWORD

# Verhindert zusätzlich das automatische Laden einer lokalen .env durch Compose.
export COMPOSE_DISABLE_ENV_FILE=1
docker compose config --quiet
```

Kein `docker compose config` ohne `--quiet` verwenden: es würde aufgelöste Werte ausgeben. Docker übernimmt Umgebungsvariablen in seine Container-Metadaten. Host-Administratoren und Benutzer mit Docker-Zugriff können sie lesen; ein Neustart funktioniert damit auch ohne erneute Eingabe. Für die spätere Neuerstellung müssen die Variablen erneut sicher bereitgestellt werden. Dieses Verfahren schreibt keine Secret-Datei, ist aber kein Secret-Vault. Kein Docker-Socket im Container.

## 4. Verbindung prüfen und starten

```bash
docker compose run --rm imap-mcp doctor \
  --mcp.command 'python -m imap_mcp.server' \
  --health.listen-addr 127.0.0.1:8080 --explain
docker compose up -d imap-mcp
docker compose ps
docker compose exec imap-mcp python -c \
  "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/readyz', timeout=3).close(); print('ready')"
unset CONTROL_PLANE_API_KEY IMAP_PASSWORD
```

`doctor`/`readyz` ersetzen den abschließenden Tool-Test nicht. Nach einem Neustart startet der Container über `unless-stopped`, sofern Docker selbst startet; ein Healthcheck allein startet einen ungesunden Container nicht neu. Bei Fehlern zunächst `docker compose logs --tail=50 imap-mcp` lokal prüfen, Logs vor dem Teilen auf vertrauliche Angaben prüfen. Zum Stoppen ohne vorhandene Shell-Secrets: `docker stop <Containername-aus-docker-ps>`; anschließend bei Bedarf `docker start <Containername>`.

## 5. In ChatGPT verbinden

Im vorgesehenen Workspace den Dialog für eigene MCP-Plugins öffnen, **Connection: Tunnel** wählen und den zugeordneten Tunnel auswählen. Die Oberfläche kann je nach Workspace abweichen. Bei diesem privaten stdio-Ziel gibt es keinen eigenen HTTP-/OAuth-Endpunkt: Zugriff wird über die authentifizierte Tunnel-Control-Plane und Workspace-/Plugin-Freigaben begrenzt. Keine öffentliche Freigabe und keine Freigabe für den ganzen Workspace als Standard.

Erst `list_folders(limit=5)`, dann eine eng begrenzte Suche und einen Nachrichtenabruf testen. Nach `fetch_message` in einem normalen Mailclient prüfen, dass die Nachricht ungelesen bleibt. Vollständig eingerichtet ist die Verbindung erst nach einem erfolgreichen ChatGPT-Toolaufruf. Der Tunnel bleibt während der Nutzung aktiv. Mailinhalte, die ChatGPT abruft, verlassen dabei den Server in Richtung OpenAI.

## Quellen und Grenzen

[OpenAI Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels), [offizieller Docker-Betrieb](https://github.com/openai/tunnel-client/blob/master/docs/deployment/docker.md), [Onboarding und Berechtigungen](https://github.com/openai/tunnel-client/blob/master/docs/onboarding.md), geprüft am 06.12.2026.

Lokal verifiziert am 06.12.2026:

- Linux-amd64-Image erfolgreich gebaut; offizieller Tunnel-Client v0.0.22 lässt sich darin ohne Root, mit schreibgeschütztem Dateisystem und entfernten Capabilities starten.
- **38 Tests unter Linux/Python 3.14.10 bestanden** (2,16 Sekunden), einschließlich MCP-stdio-Unterprozess. Testlauf ohne Netzwerkzugriff. Auch unter Windows/Python 3.14.2 bestehen weiterhin alle 38 Tests.
- Compose-Konfiguration durch Docker Compose v5.1.3 validiert; keine Portfreigaben, Benutzer 10001:10001 und Read-only-Dateisystem bestätigt. Fehlendes IMAP_PASSWORD wird abgewiesen. Nur synthetische Testwerte verwendet.
- Build und Testlauf über die lokale Podman-/WSL-Umgebung, nicht über den RHEL-Zielhost. Wegen eines lokalen WSL-cgroup-Problems wurde ausschließlich beim lokalen Test `--cgroups=disabled` verwendet; Ressourcenlimits aus Compose sind dort nicht verifiziert. Die Zielkonfiguration behält ihre Limits und benötigt keine Abschaltung von cgroups oder SELinux.

Kein Zugriff auf den Zielserver oder euren Workspace vorhanden. Kein Tunnel, API-Key oder Plugin wurde dort angelegt. Live-IMAP, Zielhost-Neustart und ChatGPT-Aufruf stehen deshalb noch aus.
