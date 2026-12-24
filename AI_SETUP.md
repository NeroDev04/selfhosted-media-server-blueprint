# Optionale KI-gestützte Einrichtung (`AI_SETUP.md`)

Die Nutzung einer KI ist **vollständig optional**. Du kannst das gesamte Blueprint auch rein manuell nach [QUICKSTART.md](QUICKSTART.md) einrichten.

Wenn du dieses öffentliche Vorlagen-Repository einer KI als Kontext gibst, soll sie dir helfen, die lokale Konfiguration an deine Hardware, dein Betriebssystem und deine gewünschten optionalen Dienste anzupassen — **ohne dass du sensible Daten teilst**.

## Verbindliche Datenschutz- & Sicherheitsregeln

> [!CAUTION]
> **NIEMALS an eine KI hochladen oder in einen Prompt kopieren:**
> - echte `.env`-Dateien, Passwörter, API-Keys, Tokens, SSH-Keys oder Webhook-URLs
> - reale öffentliche/private IPs, Tailnet-URLs, Domains, E-Mail-Adressen oder Benutzernamen
> - private Logs, Backups, SQLite-Datenbanken oder vollständige `docker inspect`-/`ps`-Dumps
> - persönliche Fotos, Dokumente, Verzeichnislisten mit privaten Dateinamen oder echte Medientitel
> - reale UUIDs/Seriennummern/Geräte-IDs, falls sie dir nicht bewusst als harmlos bekannt sind (besser anonymisieren!)

**Grundsätze:**
1. Gib echte Passwörter, Tokens und API-Keys **ausschließlich lokal** auf deinem Rechner in `.env` ein (`chmod 600 .env`).
2. Führe **keine** potenziell destruktiven Aktionen (`--apply`, Formatieren, Mounten in `/etc/fstab`, Firewall-Änderungen, `sysctl`/`udev`/`modprobe`, System-Updates, Reboots, Öffnen externer Ports) aus, ohne den vorgeschlagenen Befehl selbst geprüft und freigegeben zu haben.
3. Nutze zuerst immer `--dry-run`, `docker compose config` und `./scripts/run_tests.sh`.

## Direkt nutzbarer KI-Prompt (Copy & Paste)

Gib der KI zuerst die Dateien dieses öffentlichen Blueprint-Repos (oder dessen URL/Archiv — **nicht** deine lokale `.env`!) und füge dann diesen Prompt ein:

````text
Ich möchte das öffentliche Template "Self-Hosted Media Server Blueprint" lokal auf meinem eigenen Server ausschließlich für eigene/rechtmäßig vorhandene Medien einrichten.

Bitte halte dich strikt an diese Regeln:
1. Frage mich NICHT nach echten Credentials, Passwörtern, API-Keys, Tokens, Webhooks, IPs, Domains, E-Mail-Adressen, privaten Logs, Fotos, Datenbanken, .env-Inhalten oder echten Medientiteln. Verwende ausschließlich Platzhalter wie <MEDIA_DIR>, <BACKUP_DIR>, <TIMEZONE>, <API_KEY> oder example.invalid.
2. Schlage KEINE externen Ports, öffentlichen Admin-Oberflächen, automatischen Medienlöschungen, automatischen Host-/Container-Updates oder Reboots vor. Halte den sicheren Standard ein (127.0.0.1-Bindung, Dry-Run, Fail-Closed, Mount-Canary).
3. Verlange für jede potentiell riskante oder privilegierte Aktion (sudo, /etc/fstab, sysctl/udev/modprobe, systemd, cron, Firewall, --apply, docker compose up mit Host-Geräten) meine ausdrückliche vorherige Freigabe und erkläre das Risiko sowie den Rückweg.
4. Behaupte keine ungetestete Plattform-/Hardware-Kompatibilität (ARM/x86/GPU/OS) als garantiert; kennzeichne unbestätigte Punkte klar als zu prüfen.

Gehe schrittweise vor:
Schritt A - Lokale Bestandsaufnahme (ich führe Befehle selbst aus und gebe dir nur anonymisierte Ergebnisse zurück):
- Gib mir rein lesende Befehle, um OS/Architektur, CPU/RAM, freien Speicher, Docker/Compose-Version, verfügbare Mountpoints, GPU-Geräte (/dev/dri o. ä.), UID/GID, docker-Socket-GID und video/render-GIDs zu prüfen.
- Erinnere mich daran, private Pfade/Namen/IPs vor dem Zurücksenden zu anonymisieren.

Schritt B - Konfiguration planen:
- Empfiehl mir anhand der anonymisierten Angaben passende Werte/Platzhalter für `.env` (PUID, PGID, DOCKER_GID, TIMEZONE, Speicherpfade, CPU-/RAM-Limits, MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE).
- Frage mich, welche optionalen Overlays (z. B. GPU-Transcoding) und Compose-Profile (monitoring, updates, autoheal, remote-cloudflare, remote-tailscale, tools) ich wirklich brauche — lasse alles Unnötige aus.

Schritt C - Schrittweise Umsetzung mit Dry-Run:
- Gib mir konkrete Befehle für: `.env.example` -> `.env` (chmod 600), `./scripts/setup_host.sh --dry-run`, `./scripts/run_tests.sh`, `docker compose config`, Start des Basis-Stacks, `scripts/healthcheck.py` und `scripts/backup_configs.sh --dry-run`.
- Weise mich darauf hin, wo ich echte Secrets ausschließlich lokal eintrage (niemals im Chat!).

Schritt D - Abschluss-Checkliste:
- Prüfliste für Loopback-Bindung, Mount-Guard-Test (ohne Canary kein Start), Backup/Restore-Dry-Run und optionale Off-Site-Verschlüsselung.
````

## Beispiel: Welche anonymisierten Angaben du sicher zurückgeben darfst

```text
OS: Linux, Architektur: x86_64
CPU/RAM: <KERNE> Kerne, <RAM_GIB> GiB RAM
Docker / Compose: Docker <VERSION>, Compose v2.x
Speicher: System-SSD (<FREI_GIB> GiB frei), separates Datenlaufwerk geplant (<FREI_TIB> TiB frei)
GPU: /dev/dri vorhanden (optional)
IDs: PUID=1000, PGID=1000, DOCKER_GID=<LOKAL_EINTRAGEN>, VIDEO_GID=<LOKAL_EINTRAGEN>, RENDER_GID=<LOKAL_EINTRAGEN>
Optionale Profile gewünscht: nur Jellyfin + monitoring (kein Remote-Zugriff, kein autoheal)
```
