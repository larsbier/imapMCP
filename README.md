# IMAP Read-only MCP (Python)

MCP-Server für IMAP-Provider mit direktem TLS und Passwort- oder App-Passwort-Login. Lokal über stdio und in Docker über einen privaten Secure MCP Tunnel. Python >= 3.11, mit MCP SDK v1. Für IMAP IDLE nutzt das Docker-Image Python 3.14.

## Lokale Einrichtung (PowerShell)

```powershell
Set-Location C:\Repos\ImapMCP
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e '.[test]'
.\.venv\Scripts\python.exe -m pytest -q
```

Für die getestete Windows-Abhängigkeitsumgebung kann zuerst `.\.venv\Scripts\python.exe -m pip install -r requirements-tested.txt` ausgeführt werden. Diese Versionsaufnahme ist keine Zusicherung künftiger Sicherheitsupdates; Updates kontrolliert einspielen und testen.

Konfiguration erfolgt ausschließlich aus der Prozessumgebung. `.env.example` beschreibt die Variablen und enthält nur Platzhalter. `.env` wird absichtlich **nicht automatisch geladen**. Keine Zugangsdaten in Chat, Git, Skripte oder MCP-Konfigurationsdateien schreiben. `.gitignore` schließt lokale `.env`-Dateien vorsorglich aus.

```powershell
$env:IMAP_HOST = 'imap.example.com'
$env:IMAP_PORT = '993'
$env:IMAP_USERNAME = 'user@example.com'
$env:IMAP_TIMEOUT = '20'
# Passwort verdeckt eingeben, nicht als Befehl in der Shell-Historie ablegen:
$imapSecret = Read-Host 'IMAP-App-Passwort' -AsSecureString
$env:IMAP_PASSWORD = [System.Net.NetworkCredential]::new('', $imapSecret).Password
Remove-Variable imapSecret
try {
    .\.venv\Scripts\python.exe -m imap_mcp.server
} finally {
    Remove-Item Env:IMAP_PASSWORD -ErrorAction SilentlyContinue
}
```

Der Prozess wartet auf MCP-JSON-RPC über stdin/stdout. Er ist kein interaktives Terminalprogramm. Ein MCP-Client muss ihn als Unterprozess starten; eine unabhängig gestartete Desktop-App erbt diese Shell-Variablen nicht nachträglich. Für einen lokalen Client dessen sicheren Secret-Mechanismus oder einen aus dieser Umgebung gestarteten Client verwenden. Umgebung und Prozessspeicher sind für den Prozess und entsprechend privilegierte lokale Benutzer lesbar; das ist kein Secret-Vault.

Generische stdio-Konfiguration für Clients, die diesen Aufbau unterstützen (keine universelle ChatGPT-Konfigurationsdatei):

```json
{
  "mcpServers": {
    "imap-readonly": {
      "command": "C:\\Repos\\ImapMCP\\.venv\\Scripts\\python.exe",
      "args": ["-m", "imap_mcp.server"]
    }
  }
}
```

## Tools

| Tool | Parameter | Ausgabe |
| --- | --- | --- |
| `list_folders` | `limit=50`, maximal 100 | Unicode-Ordnernamen, `selectable`, Hinweis auf weitere Ergebnisse |
| `search_messages` | `folder=INBOX` oder `all_folders=true`, optional `subject`, `sender`, `recipient`, `since`, `until`, `text`, `unseen`, `limit=20` (max. 100), `cursor` | Absender, Empfänger, Betreff, IMAP-Empfangszeit in UTC, Ordner, Anhangsnamen und Kennungen sowie `next_cursor` |
| `fetch_message` | `folder`, `uid`, `uidvalidity`, `max_bytes=65536` (max. 262144) | Kopfzeilen und Plaintext (max. 20000 Zeichen) mit explizitem Kürzungshinweis |
| `list_attachments` | `folder`, `uid`, `uidvalidity`, optional `offset` und `limit` | Teilkennung, Dateiname, MIME-Typ, Größe laut IMAP und gegebenenfalls dekodierte Größe |
| `fetch_attachment` | `folder`, `uid`, `uidvalidity`, `part_id` aus der Liste, optional `max_bytes` | Ein MIME-Teil als eingebettete MCP-Binärressource, maximal 2 MiB dekodiert |

Mit `all_folders=true` sucht das Tool auch in „Gesendet“ und anderen auswählbaren Ordnern. Treffer sind nach Ordner gruppiert (INBOX zuerst), innerhalb des Ordners nach UID absteigend. Kopien in verschiedenen Ordnern haben eigene Kennungen. Für die nächste Seite `next_cursor` als `cursor` mit denselben Filtern übergeben. Neue Mails im bereits durchsuchten Bereich erscheinen bei einer neuen Suche. Das bisherige Feld `uids` bleibt für Einzelordner erhalten. `total` bezeichnet dort verbleibende Suchtreffer ab der aktuellen Cursorposition.

`since` und `until` sind inklusive Kalenderdaten im Format YYYY-MM-DD. Maßgeblich ist das interne IMAP-Datum. `recipient` durchsucht To, `text` verwendet die Volltextsuche des Providers. Alle Filter werden mit AND kombiniert. Nicht-ASCII-Suchbegriffe benötigen beim Provider UTF-8-SEARCH.

Für den Anhang zuerst Metadaten abfragen und dann die gewünschte `part_id` zusammen mit Ordner, UID und UIDVALIDITY übergeben. Bei Base64 oder Quoted-Printable zeigt die Liste die kodierte Größe an. Die exakte Dateigröße steht nach dem Dekodieren fest. Ob ChatGPT die eingebettete Ressource als PDF anzeigt oder einen Download anbietet, hängt von der Oberfläche ab und ist für diesen Workspace offen.

## Sicherheitsverhalten

- `IMAP4_SSL` prüft Zertifikatskette und Hostname über den Standard-TLS-Kontext. IMAPS-Port standardmäßig 993, Timeout 1–120 Sekunden je Socket-Operation.
- IMAP-Ordner werden über **EXAMINE** geöffnet. Tools lesen über **UID FETCH BODY.PEEK** ohne `\\Seen` zu setzen. Der Event-Watcher hält bei aktiven Abos eine eigene Leseverbindung zu INBOX.
- Keine Tools für Löschen, Verschieben, Flags, Upload oder Versand. Die MCP-Read-only-Annotation ist ein Hinweis; der Schutz wird im IMAP-Code umgesetzt. Providerseitig eingeschränkte Leserechte sind eine zusätzliche Absicherung.
- Die Suche liest ausgewählte Kopfzeilen und BODYSTRUCTURE. Der Textabruf lädt einen begrenzten Plaintext-Teil, der Anhangsabruf ausschließlich den gewählten Anhang. Bei HTML-only-Mails meldet das Texttool `has_plain_text=false`.
- Mailinhalt bleibt nicht vertrauenswürdig und kann Prompt-Injection enthalten. Der MCP-Client muss ihn als Daten behandeln. Kein Logging von Zugangsdaten oder Nachrichten; Providerfehler werden durch allgemeine Fehlermeldungen ersetzt. Kein lokaler Nachrichten-Cache.

## Sichere Anbindung an ChatGPT

Docker verwendet für Tools und MCP Events einen Streamable-HTTP-Endpunkt auf der Container-Loopback-Adresse. Der Secure MCP Tunnel authentifiziert den Aufruf am lokalen Endpunkt mit einem pro Start erzeugten Schlüssel. Die FRITZ!Box braucht keine Portfreigabe. Verfügbarkeit und Freigabe hängen von den Platform-Tunnelrechten und dem ChatGPT-Workspace ab.

Die [Docker-Anleitung für RHEL 9](deploy/rhel9.md) beschreibt Installation und die Zuordnung zum Workspace. Auf dem Server im Repository einfach `./install.sh` ausführen: Das Skript fragt die Parameter ab (Secrets verdeckt), baut das Image, prüft den Tunnel und startet den Container über Docker Compose mit Bereitschaftsprüfung. Es speichert keine Zugangsdaten in Dateien. Mit `./install.sh status`, `logs`, `stop` oder `restart` lässt sich der bestehende Dienst ohne erneute Eingabe verwalten. Für Updates und neue Parameter erneut `./install.sh` ausführen.

`Dockerfile` und `compose.yaml` verwenden einen eigenen Benutzer und ein schreibgeschütztes Dateisystem. Compose veröffentlicht keine Ports. Das Plugin greift über den authentifizierten Tunnel auf genau ein Postfach zu. In ChatGPT den Zugriff auf die für dieses Postfach berechtigten Personen begrenzen.

Das Event `email.received` kann in einer aktivierten ChatGPT-Work- oder Dot-Regel für INBOX abonniert werden, optional mit einem Absenderfilter. In `data` stehen ausschließlich `folder`, `uid` und `uidvalidity`. IMAP IDLE weckt den Watcher, bei Providern ohne IDLE prüft er alle 30 Sekunden. In beiden Fällen holt er ab der gespeicherten UID nach, unabhängig von gelesen oder ungelesen. Die [Docker-Anleitung](deploy/rhel9.md#5-in-chatgpt-verbinden) enthält den Live-Test.

Für eine alternative **öffentliche Server-URL ohne Secure MCP Tunnel** ist vor Inbetriebnahme eine gesonderte Erweiterung erforderlich:

1. MCP Streamable HTTP über HTTPS und eine vom ChatGPT-MCP-Client unterstützte OAuth-Anbindung implementieren und testen. Den Zugriff auf das konkrete Konto autorisieren; Tokenvalidierung (Signatur, Issuer, Audience, Ablauf), minimale Scopes und Zugriffskontrolle bei jeder Anfrage.
2. Authentifizierung verpflichtend machen, unautorisierte Zugriffe ablehnen und Host-/Origin-Prüfungen sowie Limits für Anfragen und parallele Verbindungen prüfen. IMAP-Secrets ausschließlich auf der Serverseite verwalten.
3. Erst danach die geschützte Adresse im verfügbaren ChatGPT-App-/MCP-Dialog eintragen und zunächst mit einem separaten Testpostfach prüfen. Kein ungeschützter Tunnel, kein offener Reverse Proxy, kein `0.0.0.0`-Demo-Server als Freigabe. Dies wurde hier nicht eingerichtet oder veröffentlicht.

Auch bei lokalem MCP werden abgerufene Inhalte dem verwendeten KI-Client und gegebenenfalls dessen Modellanbieter zugänglich. Vor Verwendung mit echten Mails die Datenverarbeitung und Workspace-Einstellungen prüfen und Suchumfang eng halten. Ein lokaler IMAP-Prozess allein hält die dem Modell übergebenen Inhalte nicht lokal.

Quellen, geprüft am 06.12.2026: [OpenAI: Custom MCP server](https://developers.openai.com/api/docs/guides/custom-mcp-server), [offizielles MCP Python SDK v1](https://py.sdk.modelcontextprotocol.io/v1/), [Python imaplib](https://docs.python.org/3/library/imaplib.html).

## Tests und offene Punkte

Die Tests verwenden synthetische Daten und IMAP-Mocks. Sie prüfen den stdio- und HTTP-Start, die Tool- und Event-Erkennung, signierte Webhooks, erneute Zustellung und die Fortsetzung ab dem UID-Stand.

Verifiziert am 06.12.2026 unter Windows mit Python 3.14.2, MCP SDK 1.30.0 und pytest 9.2.0: **38 Tests bestanden** (3,40 Sekunden), `pip check`: **keine Abhängigkeitskonflikte**. Zusätzlich geprüft: `.env` und `.env.local` werden ignoriert, `.env.example` bleibt versionierbar. Der Projektordner enthielt zu Beginn nur `.git`; vorhandener Anwendungscode wurde nicht überschrieben.

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m pip check
```

Offen bzw. bewusst begrenzt:

- Kein Live-Test mit einem Provider oder ChatGPT; keine echten Zugangsdaten angefordert oder gespeichert. TLS-Prüfung ist über die verwendete SSL-Konfiguration und einen simulierten Zertifikatsfehler getestet, nicht gegen einen echten TLS-Testserver.
- Passwort-/App-Passwort-Login; OAuth-only-Provider benötigen eine spätere XOAUTH2-Erweiterung. Daher kein Anspruch, jeden Provider unverändert zu unterstützen.
- Große LIST-/SEARCH-Antworten werden vom Provider zunächst vollständig empfangen; das Ausgabelimit ist keine serverseitige Pagination. imaplib besitzt zusätzlich ein Zeilenlimit. Für sehr große Postfächer wären ESEARCH/Pagination und weitere Ressourcenlimits zu ergänzen.
- Modified UTF-7 für Ordner; besondere Provider-Erweiterungen und ungewöhnliche LIST-Antworten können Anpassungen benötigen. Keine UTF8=ACCEPT-Verhandlung.
- Ein UIDVALIDITY-Wechsel setzt die Event-Basis für INBOX neu. Bereits vor dem Nachholen endgültig aus INBOX entfernte Nachrichten können fehlen. Bei unklarer Webhook-Zustellung kann ein Event mit derselben ID erneut eintreffen.
- Der Live-Test für neue Tools und Event-Zustellung im Workspace steht aus. Der Event-Adapter verwendet das in der [OpenAI-Dokumentation](https://developers.openai.com/plugins/build/mcp-events) beschriebene Streamable-HTTP-Verfahren mit `initialize`.
