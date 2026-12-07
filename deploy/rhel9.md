# Docker auf RHEL 9 hinter einer FRITZ!Box

Der Tunnel-Client und der Python-IMAP-Server laufen im selben Container. Für Events und Tools spricht der Tunnel intern mit `127.0.0.1:8787/mcp`. Der Endpunkt verlangt den pro Containerstart erzeugten privaten Tunnel-Schlüssel. Die Health-API bleibt auf `127.0.0.1:8080`. Compose veröffentlicht keine Ports.

Voraussetzungen: Docker Engine mit Compose v2 auf dem Zielhost, ausgehendes HTTPS zu api.openai.com:443 und ausgehendes IMAPS zum Mailprovider (normalerweise TCP 993). Keine FRITZ!Box-Portweiterleitung, kein DynDNS und kein öffentliches Zertifikat für den MCP-Server erforderlich. Für Build/Updates benötigt der Host zusätzlich Zugriff auf die Image-Registries und Python-Paketquellen. RHEL SELinux bleibt aktiviert; es werden keine Hostverzeichnisse eingebunden. Die Linux-Containerbasis ist Debian, der Host bleibt RHEL 9.

## 1. OpenAI-Zugriff zuerst prüfen

- [Platform-Tunneleinstellungen](https://platform.openai.com/settings/organization/tunnels) im gewünschten Platform-Konto öffnen. Erstellung benötigt **Tunnels Read + Manage**; späterer Betrieb und Auswahl in ChatGPT **Read + Use**.
- Tunnel dem richtigen ChatGPT-Team-/Business-Workspace zuordnen. Der ChatGPT-Tarif ersetzt keine Platform-Tunnelberechtigung. Falls die Funktion oder Zuordnung fehlt, muss der Platform-/Workspace-Administrator sie prüfen.
- Separaten eingeschränkten Runtime-API-Key für den Tunnel erstellen. Kein Admin-Key im Container. Tunnel-ID aufbewahren; Zugangsdaten ausschließlich lokal eingeben, nicht in diesen Chat senden.
- Dieses MVP verwendet genau ein IMAP-Konto. Zugriff auf das Plugin nur den dafür berechtigten Personen geben. Workspace-Mitgliedschaft allein soll keine Freigabe privater Mails bedeuten. Kein individueller Postfach-Login und keine Benutzertrennung im MCP-Server implementiert.

## 2. Installation und Updates mit dem Skript

Im ausgecheckten Repository auf dem RHEL-Server ausführen:

```bash
cd ~/ImapMCP
git pull --ff-only
./install.sh
```

Den Pfad bei Bedarf an den eigenen Checkout anpassen. Alternativ ist `bash install.sh` möglich. Docker Engine muss laufen und der aufrufende Benutzer darauf zugreifen dürfen. Das Skript installiert Docker oder Systempakete nicht automatisch. Benötigt wird eine aktuelle Compose-v2-Version mit `up --wait --wait-timeout` (auch Compose v5 ist geeignet).

Das Skript fragt IMAP-Hostname, IMAPS-Port (Standard 993), Benutzername, App-Passwort, Timeout (Standard 20 Sekunden), Tunnel-ID und eingeschränkten OpenAI-Runtime-Key ab. Passwort und API-Key werden verdeckt eingegeben. Es prüft die Eingaben, validiert Compose, baut das Image und führt die Tunnel-Diagnose aus. Erst danach startet es den Dienst über Compose und wartet bis zu 180 Sekunden auf den erfolgreichen Healthcheck. Bei Fehlern endet es mit einem Fehlerstatus; es setzt die bestehende Konfiguration nicht automatisch zurück.

Keine `.env`- oder sonstige Secret-Datei wird angelegt, vorhandene `.env`-Dateien werden nicht geladen oder verändert. Werte liegen nur in der Skriptumgebung und werden von Compose an Docker übergeben. Docker speichert die Container-Umgebung in seinen administrativ lesbaren Metadaten; Host-Administratoren und Benutzer mit Docker-Zugriff können die Werte lesen. Das ist kein Secret-Vault. Ein Host-/Container-Neustart verwendet die gespeicherte Container-Konfiguration, ohne erneute Eingabe. Beim erneuten Installieren oder einer Konfigurationsänderung die Werte erneut eingeben; bereits gesetzte Prozessvariablen lassen sich mit Enter übernehmen.

Auch für Updates `git pull --ff-only` und `./install.sh` ausführen. Docker stellt dem neu erstellten Container die gerade eingegebenen Werte bereit. Das Skript erstellt keinen Tunnel und kein Plugin auf OpenAI Platform bzw. in ChatGPT; diese müssen nach Abschnitt 1 bzw. 5 vorhanden sein oder eingerichtet werden.

Der Runtime-Build verwendet explizit den offiziellen Tunnel-Client v0.0.22. Die Python-Abhängigkeiten sind in requirements-tested.txt erfasst; die Python-Basis folgt dem 3.14-slim-Tag. Vor dauerhaftem produktivem Betrieb Updates kontrolliert prüfen und die freigegebenen Basisimages ggf. zusätzlich auf Digests festlegen. Docker unterstützt grundsätzlich Linux amd64 und arm64, lokal geprüft wird amd64; kein ARM-/RHEL-Test zugesichert.

## 3. Verwaltung über Compose

```bash
./install.sh status
./install.sh logs
./install.sh stop
./install.sh restart
```

Diese Befehle fragen keine Zugangsdaten ab und verwalten ausschließlich den bestehenden Container per Compose. Für die reine Compose-Konfigurationsprüfung werden intern Platzhalter verwendet: `ps`, `logs`, `stop` und `restart` erstellen keinen Container und ändern dessen Umgebung nicht. Ein Neustart übernimmt daher keine geänderten Parameter; dafür erneut `./install.sh` ausführen. Logs vor dem Teilen lokal auf vertrauliche Angaben prüfen.

Nach einem Neustart startet der Container über `unless-stopped`, sofern Docker selbst startet und der Container nicht zuvor bewusst gestoppt wurde. Ein Healthcheck allein startet einen ungesunden Container nicht neu. Kein `docker compose config` ohne `--quiet` mit gesetzten Secrets verwenden: es würde aufgelöste Werte ausgeben.

Falls ein älteres Image mit `log level requires 'struct-text' or 'json' log format` neu startet: `git pull --ff-only` und anschließend `./install.sh` ausführen. Der korrigierte Startbefehl setzt neben `--log.level warn` auch `--log.format json`. Ein bloßes `restart` übernimmt keinen geänderten Image-Startbefehl; der Container muss aus dem neu gebauten Image neu erstellt werden.

## 4. Tests ohne echte Zugangsdaten

```bash
docker build --target test -t imap-mcp-test:local .
docker run --rm --network none --read-only --tmpfs /tmp:rw,nosuid,size=64m imap-mcp-test:local
```

Die Installer-Tests ersetzen Docker durch ein Testprogramm und prüfen Eingaben, unveränderte Sonderzeichen in Passwörtern, Abbruch, Fehler bei Build/Tunnelprüfung/Start, Arbeitsverzeichnisse mit Leerzeichen und Verwaltungsbefehle ohne erneute Eingabe. Ausschließlich synthetische Zugangsdaten. Das temporäre Testverzeichnis muss ausführbar sein, damit das simulierte Docker-Programm gestartet werden kann; der produktive Compose-Container behält `/tmp` mit `noexec`.

Ein zusätzlicher Container-Test liest den produktiven CMD direkt aus dem Dockerfile, startet damit den echten Tunnel-Client und prüft dessen lokale `/healthz`-Antwort. Eine ausschließlich lokale, nicht erreichbare Control-Plane-Adresse verhindert externe Verbindungen. Damit werden ungültige Kombinationen von Startoptionen erkannt. Dieser Test prüft den Prozessstart, nicht die Tunnel-Authentifizierung oder `/readyz` gegen OpenAI.

## 5. In ChatGPT verbinden

Das private Plugin **Lars TestMCP** nach dem Container-Update in ChatGPT neu scannen. Bei einer Ersteinrichtung **Verbindung → Tunnel** wählen. Der MCP-Server verwendet das bestehende Tunnel- und Workspace-Zugriffsmodell für ein einzelnes Postfach. Der Container kann einzelne Workspace-Mitglieder nicht unterscheiden. Plugin-Zugriff daher auf die zum Postfach berechtigten Personen begrenzen.

Erst `list_folders(limit=5)`, dann eine Suche über mehrere Ordner und einen gezielten Anhang testen. Mailinhalte, die ChatGPT abruft, werden an OpenAI übergeben.

Für den Event-Test muss euer Workspace MCP Events und ereignisgesteuerte Aufgaben zulassen. Einen Dot oder ChatGPT Work im Cloud-Modus verwenden. Nach dem Scan sollte unter den Plugin-Funktionen `email.received` erscheinen.

1. Eine Regel für `email.received` in INBOX aktivieren, zunächst mit einer Testadresse als optionalem Absenderfilter. Den Dot für den Test nur die Nachrichtenkennung melden lassen.
2. Eine neue Mail von dieser Adresse senden und sie sofort am Handy öffnen. Der Dot sollte einmal für die erhaltene UID aufwachen. Eine Mail von einer anderen Adresse sollte bei aktivem Filter keinen Lauf auslösen.
3. Den Container mit `./install.sh stop` anhalten, eine weitere passende Mail senden und am Handy öffnen. Mit `./install.sh restart` starten. Die zweite UID sollte nachgeholt werden, die erste sollte keinen weiteren Lauf auslösen.
4. Die Regel in ChatGPT stoppen und bestätigen, dass weitere Mails keine Läufe auslösen.

Die erste Aktivierung beginnt bei der aktuellen UIDNEXT. Abos, UID-Stand und ausstehende IDs liegen im privaten Docker-Volume `imap-event-state`. Dazu gehören Callback-URLs und Signaturschlüssel, die nur für die Webhook-Zustellung verwendet werden. Das Volume bei normalen Updates behalten. Nach einer uneindeutigen Antwort kann der Container erneut zustellen, behält dabei aber dieselbe Event-ID. Die echte Verarbeitung im Dot ist separat zu prüfen.

Für das Abonnement verifiziert der Container den signierten HTTPS-Callback. Standardmäßig sind `connectors.api.openai.com` und `connectors.api.openai.org` als Callback-Hosts erlaubt. Ausgehenden HTTPS-Zugriff auf den im Workspace verwendeten Host erlauben. Falls euer Workspace einen anderen Host verwendet, den bestätigten Host über `IMAP_EVENT_CALLBACK_HOSTS` vor dem Installationslauf setzen. Mit `IMAP_EVENTS_ENABLED=0 ./install.sh` kann der Container bei Bedarf im bisherigen stdio-Modus ohne Events laufen.

## Quellen und Grenzen

[OpenAI Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels), [offizieller Docker-Betrieb](https://github.com/openai/tunnel-client/blob/master/docs/deployment/docker.md), [Onboarding und Berechtigungen](https://github.com/openai/tunnel-client/blob/master/docs/onboarding.md), geprüft am 06.12.2026.

Lokal verifiziert am 06.12.2026:

- Linux-amd64-Image erfolgreich gebaut; offizieller Tunnel-Client v0.0.22 lässt sich darin ohne Root, mit schreibgeschütztem Dateisystem und entfernten Capabilities starten.
- **50 Tests unter Linux/Python 3.14.10 bestanden** (6,76 Sekunden), einschließlich MCP-stdio-Unterprozess und 12 Installer-Tests. Testlauf ohne Netzwerkzugriff. ShellCheck meldet keine Befunde im Bash-Skript.
- Compose-Konfiguration durch Docker Compose v5.1.3 validiert; keine Portfreigaben, Benutzer 10001:10001 und Read-only-Dateisystem bestätigt. Fehlendes IMAP_PASSWORD wird abgewiesen. Nur synthetische Testwerte verwendet.
- Build und Testlauf über die lokale Podman-/WSL-Umgebung, nicht über den RHEL-Zielhost. Wegen eines lokalen WSL-cgroup-Problems wurde ausschließlich beim lokalen Test `--cgroups=disabled` verwendet; Ressourcenlimits aus Compose sind dort nicht verifiziert. Die Zielkonfiguration behält ihre Limits und benötigt keine Abschaltung von cgroups oder SELinux.

Nachprüfung am 07.12.2026 nach Korrektur des Log-Formats: **51 Linux-Tests bestanden** (15,28 Sekunden). Der neue Starttest bestätigt mit dem echten Tunnel-Client die lokale `/healthz`-Antwort für den korrigierten Dockerfile-Startbefehl, ohne Verbindung zu OpenAI oder einem echten Postfach.

Suche, MIME-Teilabruf und Events wurden mit **60 Tests im Linux-Container** geprüft. Beide Startmodi verwenden den echten Tunnel-Client. Tests für die Event-Zustellung simulieren IMAP und den Webhook-Empfänger. Die Live-Prüfung mit dem Workspace und dem Dot folgt nach dem Update.
