# Manueller Schnellstart (ohne KI)

Diese Anleitung beschreibt die vollständige Einrichtung ohne KI-Werkzeuge.

## 1. Voraussetzungen

- Linux-Host mit installiertem Docker Engine und Docker Compose Plugin (`docker compose version`)
- `python3` (Version 3.11+ empfohlen; getestet mit Python 3.12.3)
- `bash`, `sh`, `gzip`, GNU `tar`
- Optional für `scripts/media_audit.py --probe`: `ffprobe` (aus `ffmpeg`)
- Optional für Off-Site-Backups: `rclone` (mit lokal eingerichtetem, idealerweise verschlüsseltem `crypt`-Remote)

> [!NOTE]
> Die Skripte wurden auf Linux `x86_64` getestet. Auf ARM64, macOS oder Windows müssen Image-Tags, GNU-`tar`-Optionen und Bind-Mounts vorab lokal geprüft werden.

## 2. Konfiguration anlegen

1. Repository lokal klonen oder entpacken.
2. Beispiel-Umgebung kopieren und Zugriffsrechte einschränken:
   ```bash
   cp .env.example .env
   chmod 600 .env
   ```
3. Eigene Benutzer-/Gruppen-IDs ermitteln:
   ```bash
   id -u
   id -g
   ```
   Die Werte in `.env` als `PUID` und `PGID` eintragen.
4. `TIMEZONE` in `.env` auf eine gültige IANA-Zeitzone setzen (z. B. `UTC`).
5. Verzeichnisse und Ressourcenlimits an die eigene Hardware anpassen:
   - `CONFIG_DIR`, `DATA_ROOT`, `MEDIA_DIR`, `TRANSCODE_DIR`, `BACKUP_DIR`, optional `MIRROR_DIR`
   - `JELLYFIN_MEM_LIMIT`, `JELLYFIN_MEM_RESERVATION`, `JELLYFIN_CPUS`

## 3. Verzeichnisse & Mount-Guard einrichten

Der Mount-Guard verhindert standardmäßig (`MOUNT_GUARD_ENABLED=true`, `MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=true`), dass Jellyfin auf einem leeren Ordner startet, falls eine externe Medienplatte nicht eingehängt ist.

- **Variante A: Separates Medienlaufwerk (empfohlen)**
  1. Eigenes Laufwerk per UUID (`sudo blkid`) in `/etc/fstab` unter dem gewünschten `MEDIA_DIR` (z. B. `/srv/media`) eintragen und mounten.
  2. Verzeichnisse anlegen und Canary-Datei auf dem **gemounteten** Datenträger erstellen:
     ```bash
     ./scripts/setup_host.sh --dry-run
     ./scripts/setup_host.sh --apply --create-canary
     touch "<DEIN_MEDIA_DIR>/.mount_ok"
     ```
  3. Prüfen, dass `DATA_ROOT` und `MEDIA_DIR` unterschiedliche Device-IDs haben:
     ```bash
     stat -c '%d %n' "<DEIN_DATA_ROOT>" "<DEIN_MEDIA_DIR>"
     ```

- **Variante B: Einzelne Festplatte / lokaler Testbetrieb**
  Nur wenn bewusst kein separates Medienlaufwerk genutzt wird:
  - In `.env` setzen: `MOUNT_GUARD_REQUIRE_SEPARATE_DEVICE=false`
  - Verzeichnisse und Canary lokal anlegen:
    ```bash
    ./scripts/setup_host.sh --apply --create-canary
    touch "<DEIN_MEDIA_DIR>/.mount_ok"
    ```

## 4. Konfiguration prüfen & Basis-Stack starten

```bash
# 1. Optionale isolierte Template-Tests ausführen
./scripts/run_tests.sh

# 2. Compose-Syntax prüfen
docker compose config >/dev/null

# 3. Core-Service (nur Jellyfin auf 127.0.0.1:8096) starten
docker compose up -d
docker compose ps
```

Danach `http://127.0.0.1:8096` lokal öffnen (oder per SSH-Portforwarding `ssh -L 8096:127.0.0.1:8096 <host>`) und den Jellyfin-Einrichtungsassistenten abschließen.

> [!CAUTION]
> `BIND_ADDRESS` nur ändern, wenn der Zugriff durch einen eigenen Reverse Proxy mit TLS/Authentifizierung oder ein privates VPN abgesichert ist.

## 5. Optionale GPU-Transcoding-Overlays

Ohne Overlay nutzt Jellyfin Software-Transcoding (hardwareunabhängiger Standard).

```bash
# Gruppen-IDs lokal prüfen:
getent group video render

# In .env ggf. VIDEO_GID, RENDER_GID, DRI_DEVICE_PATH, LIBVA_DRIVER_NAME setzen:
docker compose -f docker-compose.yml -f compose/gpu-intel.yml up -d
# oder generisch VA-API:
docker compose -f docker-compose.yml -f compose/gpu-vaapi-generic.yml up -d
# oder NVIDIA-Beispiel (erfordert Host-Treiber + NVIDIA Container Toolkit; hier ungetestet):
docker compose -f docker-compose.yml -f compose/gpu-nvidia.yml up -d
```

## 6. Optionale Compose-Profile

Alle Profile sind standardmäßig aus. Benötigte Platzhalter/Secrets vorher lokal in `.env` setzen:

- **Monitoring (`socket-proxy`, `beszel`, `beszel-agent`, `dozzle`):**
  1. `DOCKER_GID` setzen (`stat -c '%g' /var/run/docker.sock`)
  2. `BESZEL_AGENT_KEY` lokal eintragen (nach erstem Start von `beszel` auf `127.0.0.1:8090` generiert)
  3. `docker compose --profile monitoring up -d`
- **Update-Hinweise (`diun`, kein Auto-Update):**
  `DOCKER_GID` setzen und `docker compose --profile updates up -d`
- **Opt-in Autoheal (Docker-Socket RW! Vorher [SECURITY.md](SECURITY.md) lesen):**
  `docker compose --profile autoheal up -d`
- **Remote-Zugriff (Cloudflare Tunnel / Tailscale):**
  Nur nach bewusster Sicherheitsentscheidung mit eigenem Konto/Token (`--profile remote-cloudflare` bzw. `--profile remote-tailscale`).
- **On-Demand Web-Editor (`code-server`):**
  Starkes `CODE_SERVER_PASSWORD` in `.env` setzen (`127.0.0.1:8443`), dann `docker compose --profile tools up -d`.

## 7. Optionale Host-Vorlagen (`host/`)

Dateien in `host/` werden **niemals automatisch** installiert oder aktiviert:
- `host/sysctl/99-mediaserver.conf.example`
- `host/udev/70-usb-hdd-no-autosuspend.rules.example`
- `host/modprobe/disable-powerclamp.conf.example`
- `host/systemd/*.example`
- `host/crontab.example`

Erst kopieren (`.example` entfernen), alle `<PLATZHALTER>` ersetzen, Kommentare gezielt prüfen und danach bewusst manuell oder über `scripts/setup_host.sh --apply --install-...` übernehmen.

## 8. Optionale `ffprobe`-Speicherbegrenzung

Für Hosts mit wenig RAM liegt unter `templates/jellyfin/custom-cont-init.d/20-ffprobe-wrapper.sh.example` ein optionales Wrapper-Skript für `linuxserver/jellyfin`. Nur bei Bedarf nach `<CONFIG_DIR>/jellyfin/custom-cont-init.d/20-ffprobe-wrapper.sh` kopieren, ausführbar machen und als Read-only-Mount einbinden.
