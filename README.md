# IMAP Read-only MCP (Python)

Lokaler MCP-Server für IMAP-Provider mit direktem TLS/IMAPS und Passwort- oder App-Passwort-Login. Kein HTTP-Endpunkt, kein SMTP und keine öffentliche Freigabe. Python >= 3.11; verifiziert mit Python 3.14 unter Windows. Bewusst MCP SDK v1 (`mcp<2`), damit keine ungeprüfte Migration auf die andere v2-API erfolgt.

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
| `search_messages` | `folder=INBOX`, optional `subject`, `sender`, `since=YYYY-MM-DD`, `unseen`, `limit=20` (max. 100) | UIDs absteigend, UIDVALIDITY, Anzahl und Kürzungshinweis |
| `fetch_message` | `uid`, `uidvalidity` aus Suche, `folder=INBOX`, `max_bytes=65536` (max. 262144) | begrenzte Header, Plaintext (max. 20000 Zeichen), Kürzungshinweise |

Beispiel: `search_messages(folder="INBOX", unseen=true, limit=5)`, danach `fetch_message(uid=123, uidvalidity="42", folder="INBOX")` mit den tatsächlich zurückgegebenen Werten. UIDs gelten nur zusammen mit Ordner und UIDVALIDITY. Die Reihenfolge entspricht UID-Vergabe, nicht zwingend dem Datum im E-Mail-Header. Suchfilter werden mit AND kombiniert; keine freien IMAP-Kommandos. Nicht-ASCII-Suchbegriffe benötigen UTF-8-SEARCH-Unterstützung des Providers.

## Sicherheitsverhalten

- Ausschließlich `IMAP4_SSL` mit `ssl.create_default_context()`: Zertifikatskette und Hostname werden geprüft, keine Abschaltoption, kein Klartext-Fallback. Port standardmäßig 993; Timeout 1–120 Sekunden je Socket-Operation.
- Jede Operation baut eine eigene Verbindung auf. Zugriff auf Ordner durch `select(readonly=True)`, das in imaplib **EXAMINE** sendet. Nachrichten ausschließlich über **UID FETCH BODY.PEEK[]**: kein Setzen von `\\Seen`. Beim Aufräumen nur LOGOUT, niemals CLOSE oder EXPUNGE.
- Keine Tools für Löschen, Verschieben, Flags, Upload oder Versand. Die MCP-Read-only-Annotation ist ein Hinweis; der Schutz wird im IMAP-Code umgesetzt. Providerseitig eingeschränkte Leserechte sind eine zusätzliche Absicherung.
- Begrenzte Werkzeugergebnisse und partieller Nachrichtenabruf mit einem zusätzlichen Byte zur Erkennung einer Kürzung. Anhänge und HTML werden nicht ausgegeben, URLs nicht besucht und E-Mail-Anweisungen nicht ausgeführt. Die heruntergeladene MIME-Teilmenge kann dennoch HTML/Anhangsdaten enthalten, die lokal beim Parsen verworfen werden.
- Mailinhalt bleibt nicht vertrauenswürdig und kann Prompt-Injection enthalten. Der MCP-Client muss ihn als Daten behandeln. Kein Logging von Zugangsdaten oder Nachrichten; Providerfehler werden durch allgemeine Fehlermeldungen ersetzt. Kein lokaler Nachrichten-Cache.

## Sichere Anbindung an ChatGPT

Dieser Stand ist ein **lokaler stdio-Server** für einen entsprechenden MCP-Client. Für euren Server hinter einer FRITZ!Box ist der **Secure MCP Tunnel** vorgesehen: Der offizielle Tunnel-Client startet den Python-Server direkt als stdio-Unterprozess und kommuniziert ausgehend per HTTPS mit OpenAI. Dafür sind kein eigener HTTP-Endpunkt und keine Portfreigabe erforderlich. Verfügbarkeit und Freigabe hängen von den Platform-Tunnelrechten und dem ChatGPT-Workspace ab.

Die [Docker-Anleitung für RHEL 9](deploy/rhel9.md) beschreibt Installation und die Zuordnung zum Workspace. Auf dem Server im Repository einfach `./install.sh` ausführen: Das Skript fragt die Parameter ab (Secrets verdeckt), baut das Image, prüft den Tunnel und startet den Container über Docker Compose mit Bereitschaftsprüfung. Es speichert keine Zugangsdaten in Dateien. Mit `./install.sh status`, `logs`, `stop` oder `restart` lässt sich der bestehende Dienst ohne erneute Eingabe verwalten. Für Updates und neue Parameter erneut `./install.sh` ausführen.

`Dockerfile` und `compose.yaml` verwenden einen eigenen Benutzer, ein schreibgeschütztes Dateisystem und keine veröffentlichten Ports. Der Tunnel nutzt authentifizierte Platform-Zugriffe; nur berechtigte Nutzer dürfen das Plugin verwenden. Der Server selbst unterscheidet keine Benutzer und bedient genau ein konfiguriertes Postfach. Der Zielserver und der Workspace wurden noch nicht eingerichtet.

Für eine alternative **öffentliche Server-URL ohne Secure MCP Tunnel** ist vor Inbetriebnahme eine gesonderte Erweiterung erforderlich:

1. MCP Streamable HTTP über HTTPS und eine vom ChatGPT-MCP-Client unterstützte OAuth-Anbindung implementieren und testen. Den Zugriff auf das konkrete Konto autorisieren; Tokenvalidierung (Signatur, Issuer, Audience, Ablauf), minimale Scopes und Zugriffskontrolle bei jeder Anfrage.
2. Authentifizierung verpflichtend machen, unautorisierte Zugriffe ablehnen und Host-/Origin-Prüfungen sowie Limits für Anfragen und parallele Verbindungen prüfen. IMAP-Secrets ausschließlich auf der Serverseite verwalten.
3. Erst danach die geschützte Adresse im verfügbaren ChatGPT-App-/MCP-Dialog eintragen und zunächst mit einem separaten Testpostfach prüfen. Kein ungeschützter Tunnel, kein offener Reverse Proxy, kein `0.0.0.0`-Demo-Server als Freigabe. Dies wurde hier nicht eingerichtet oder veröffentlicht.

Auch bei lokalem MCP werden abgerufene Inhalte dem verwendeten KI-Client und gegebenenfalls dessen Modellanbieter zugänglich. Vor Verwendung mit echten Mails die Datenverarbeitung und Workspace-Einstellungen prüfen und Suchumfang eng halten. Ein lokaler IMAP-Prozess allein hält die dem Modell übergebenen Inhalte nicht lokal.

Quellen, geprüft am 06.12.2026: [OpenAI: Custom MCP server](https://developers.openai.com/api/docs/guides/custom-mcp-server), [offizielles MCP Python SDK v1](https://py.sdk.modelcontextprotocol.io/v1/), [Python imaplib](https://docs.python.org/3/library/imaplib.html).

## Tests und offene Punkte

Die Tests verwenden ausschließlich synthetische Daten und IMAP-Mocks. Zusätzlich startet ein Integrationstest den echten MCP-Server als stdio-Unterprozess, initialisiert ihn, prüft alle drei Tool-Schemata und den Fehler bei fehlender Konfiguration. Kein Test öffnet ein echtes Postfach.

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
- Partieller MIME-Abruf kann unvollständigen oder leeren Text liefern. HTML-only-Mails bleiben ohne Text; kein Anhangsdownload, kein HTML-Rendering. Bei Bedarf bis zum festen Maximum erneut abrufen.
- SDK v1 ist die explizit begrenzte Wartungslinie. Migration auf v2, öffentlicher HTTP-Transport und eigener OAuth-Server sind nicht Bestandteil dieses MVP. Die vorbereitete Docker-Tunnel-Anbindung benötigt noch einen Ende-zu-Ende-Test auf dem Zielserver und in ChatGPT.
