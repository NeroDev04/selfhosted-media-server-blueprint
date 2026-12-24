# Sicherheitshinweise (`SECURITY.md`)

## Kern-Sicherheitsgarantien der Vorlage

1. **Keine öffentlichen Ports im Standard:**
   Alle veröffentlichten Ports in `docker-compose.yml` binden an `${BIND_ADDRESS:-127.0.0.1}`. Ein Zugriff aus dem LAN oder Internet ist nur nach bewusster Änderung oder über einen abgesicherten Reverse Proxy / VPN möglich.
2. **Kein öffentliches Admin-Interface:**
   `beszel`, `dozzle`, `socket-proxy` und `code-server` liegen in deaktivierten Profilen und binden auf Loopback.
3. **Keine Standardpasswörter oder eingebauten Tokens:**
   `.env.example` enthält ausschließlich leere Felder bzw. `*.example.invalid`-Platzhalter. `code-server` verweigert den Start per Entrypoint-Prüfung ohne `CODE_SERVER_PASSWORD`, `socket-proxy` fällt ohne `DOCKER_GID` auf `65534:65534` zurück (kein Zugriff auf `/var/run/docker.sock`), und `cloudflared`/`beszel-agent` erhalten keine Dummy-Tokens.
4. **Read-Only Medien-Mount:**
   Jellyfin erhält `${MEDIA_DIR}` standardmäßig mit `:ro,rslave`.
5. **Keine automatischen Löschungen, Updates oder Reboots:**
   - Medien-Audit (`scripts/media_audit.py`) ist strikt lesend.
   - `scripts/container_update_report.py` besitzt keinen Auto-Update-Pfad.
   - `scripts/docker_maintenance.sh` erfordert `--apply` plus einzelne `DOCKER_PRUNE_*=true`-Flags.
   - `scripts/host_maintenance.py` erfordert `--apply` plus `host_updates_enabled: true`; ein Reboot erfordert zusätzlich `reboot.enabled: true` **und** `--allow-reboot` sowie erfolgreiche Kernel-/Wochenlimit-Prüfungen.
6. **Secret-Hygiene im Code & Logging:**
   - `scripts/toolkit/http_client.py` maskiert Query-Secrets (`api_key`, `apikey`, `token`, `password`, `secret`, `key`, `access_token`), `Bearer`-Tokens und Discord-Webhook-Tokens.
   - `scripts/backup_configs.sh` schließt `.env` standardmäßig aus (`BACKUP_INCLUDE_ENV=false`).

## Risiken optionaler Profile (vor Aktivierung lesen)

| Profil / Dienst | Risiko | Empfehlung |
| :--- | :--- | :--- |
| `monitoring` / `updates` (`socket-proxy`) | Ermöglicht lesenden Zugriff auf Docker-Container-/Image-Metadaten (inkl. Env-Metadaten!). | Nur auf isoliertem `socket-proxy-net` nutzen; `DOCKER_GID` korrekt setzen; niemals Port `2375` extern freigeben. |
| `autoheal` | Mountet `/var/run/docker.sock` **read-write** (äquivalent zu weitreichenden Host-Rechten bei Kompromittierung). | Nur aktivieren, wenn zwingend gewünscht; Image per SHA-256-Digest pinnen; Label-Opt-in (`autoheal=true`) beibehalten. |
| `tools` (`code-server`) | Vollwertige Browser-IDE im Container. | Nur lokal (`127.0.0.1`), starkes Passwort, Workspace ist standardmäßig `:ro`. Nach Nutzung stoppen. |
| `remote-cloudflare` / `remote-tailscale` | Ermöglicht Fernzugriff auf lokale Dienste. | MFA/Zero-Trust-Policies, minimale Expositionsfläche, kein direktes Freigeben von `socket-proxy`/`dozzle`/`beszel` ohne starke Auth. |
| `host_maintenance.py` als `root` | Führt Paket-Updates auf dem Host aus. | Nur als root-eigene Kopie (`root:root 0750`) mit root-eigener Policy (`0644`) installieren; niemals direkt aus einem benutzerbeschreibbaren Repo-Ordner als root ausführen! |

## Umgang mit Backup-Archiven

Wenn `BACKUP_INCLUDE_ENV=true` gesetzt wird, enthält das erzeugte `.tar.gz` Klartext-Secrets. Archiviere Backups in diesem Fall mit restriktiven Rechten (`0700`/`0600`) und verschlüssele Off-Site-Kopien (z. B. mit `rclone crypt`, `age` oder `restic`).

## Melden von Sicherheitsproblemen

Sicherheitslücken bitte vertraulich über die GitHub-Funktion **Private vulnerability reporting** (`Security` → `Advisories`) melden — es wird bewusst keine private E-Mail-Adresse veröffentlicht.
