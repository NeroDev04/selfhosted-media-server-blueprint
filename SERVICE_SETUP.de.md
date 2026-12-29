# Checklisten für die Ersteinrichtung (Bazarr, Seerr, Maintainerr & optionale Jellyfin-Plugins)

English: [SERVICE_SETUP.md](SERVICE_SETUP.md)

Diese Anleitung deckt die übrigen optionalen Dienste ab, die beim Erstsetup bewusst manuell (oder streng opt-in) bleiben, weil sie persönliche Anmeldungen, eigene Provider-Konten, Richtlinienentscheidungen oder hardwareabhängige Einstellungen erfordern.

> [!NOTE]
> Es werden weder Untertitel-Provider, Indexer, Usenet-Zugänge, Benutzerkonten noch destruktive Löschregeln oder Drittanbieter-Plugin-Binaries mitgeliefert oder automatisch aktiviert.

---

## 1. Bazarr (`--profile media-management`, gepinnt `v1.6.3-ls378`)

### Optionale Basiskopplung per API (nur Radarr/Sonarr-Verbindung)
- Standardmäßig bleibt Bazarr in `scripts/bootstrap_stack.py` komplett manuell (`bazarr_link=false`; ebenfalls als `bazarr_link` über `scripts/web_panel.py --enable-apply` verfügbar).
- Auf explizites Opt-in verknüpft der Helper **ausschließlich** interne `Radarr`/`Sonarr`-Hosts, Ports, Base-URL, SSL-Flag und API-Key (0 Untertitel-Provider, 0 Sprachprofile, keine Auth-Änderungen, secret-freies `0600`-Backup vor Änderung, Readback-Prüfung per `GET`, nur unveränderte Defaults):
  ```bash
  python3 scripts/bootstrap_stack.py --env-file .env --loopback --profiles media-management --bazarr-link --dry-run
  python3 scripts/bootstrap_stack.py --env-file .env --loopback --profiles media-management --bazarr-link --apply --yes
  ```
- Optionales `--discover-keys` liest `auth.apikey` aus `<CONFIG_DIR>/bazarr/config/config.yaml` mit vollständiger `O_NOFOLLOW`-Prüfung nur dann, wenn `--bazarr-link` explizit aktiv ist (manuelles `BAZARR_API_KEY` in `.env` gewinnt immer).

### Manuelle Checkliste
1. **API-Key & Authentifizierung:** Authentifizierung passend zur lokalen Erreichbarkeit prüfen (`BIND_ADDRESS=127.0.0.1` beibehalten, außer hinter einem abgesicherten Reverse-Proxy). Den API-Key findest du unter *Settings → General → Security*.
2. **Sprachen & Profil:** Unter *Settings → Languages* nur benötigte Sprachen aktivieren und ein neutrales Sprachprofil anlegen (z. B. bevorzugte Sprache plus optionale Forced-/Zweitsprache samt Cutoff passend zum eigenen Bedarf).
3. **Treffer-Scores:** Konservative Mindest-Scores wählen (bei Serien meist höher als bei Filmen), um asynchrone Untertitel zu vermeiden.
4. **Eingebettete Untertitel & Upgrades:** Prüfen, ob `use_embedded_subs` zur eigenen Bibliothek passt; Untertitel-Upgrades nur bei Bedarf und mit sinnvollem Prüfintervall aktivieren.
5. **Untertitel-Provider:** Nur eigene autorisierte Provider-Konten/Keys unter *Settings → Providers* eintragen.

---

## 2. Seerr (`--profile requests`, gepinnt `v3.5.2`, ungepatchtes Upstream)

Seerr bleibt ungepatcht und verlangt zuerst eine persönliche Jellyfin-Admin-Erstanmeldung, bevor API-Key oder Einstellungen existieren — daher bewusst **keine** API-Automatisierung.

1. **Erstanmeldung:** `http://127.0.0.1:5055` öffnen und mit dem eigenen Jellyfin-Admin-Konto anmelden.
2. **Rollen & Standardrechte (Least-Privilege):** Unter *Settings → Users* Auto-Approval, Request-Verwaltung oder Admin-Rechte nicht pauschal vergeben, sondern bewusst pro Benutzer freischalten.
3. **Teilrequests (Serien):** *Partial Requests* (`partial_requests_enabled`) aktivieren, falls Nutzer einzelne Staffeln statt ganzer Serien anfragen sollen.
4. **Sprache & Regionen:** UI-Sprache, *Discover Region* und *Streaming Region* (z. B. `DE` oder eigene Region) unter *Settings → General* setzen.
5. **Radarr / Sonarr verbinden:** `http://radarr:7878` und `http://sonarr:8989` mit eigenem Standard-Qualitätsprofil, Root-Ordner (`/data/media/movies` / `/data/media/tv`), `enableSeasonFolders` und konservativer Mindestverfügbarkeit (z. B. `released`) eintragen.
6. **API-Key (optional):** Nur erzeugen, wenn `media-sync` für Anfrage-/Retention-Integration genutzt wird (`SEERR_API_KEY` in `0600`-`.env`).

---

## 3. Maintainerr (`--profile retention`, gepinnt `3.34.0`)

Maintainerr erstellt **niemals** automatisch destruktive Löschregeln. Medien bleiben standardmäßig schreibgeschützt gemountet (`/data/media:ro,rslave`).

1. **Verbindungen:** Jellyfin (`http://jellyfin:8096`), Radarr (`http://radarr:7878`), Sonarr (`http://sonarr:8989`) und optional Seerr (`http://seerr:5055`) verbinden.
2. **Erst trocken testen:** Regeln immer zuerst im Vorschau-/Testmodus prüfen, bevor eine Collection-Aktion aktiviert wird.
3. **Wichtige Regel-/Collection-Flags:**
   - **`forceSeerr`:** Entfernt/bereinigt zugehörige Seerr-Anfragen beim Löschen. Nur aktivieren, wenn das ausdrücklich gewünscht ist.
   - **`arrAction`:** Steuert die Aktion in Radarr/Sonarr nach Ablauf (z. B. Unmonitor statt sofortiger Dateilöschung). Zuerst nicht-destruktive Optionen nutzen.
   - **`visibleOnHome` / `visibleOnRecommended`:** Standardmäßig **aus (`false`)** lassen, damit temporäre Aufräum-Collections die Startseiten nicht überladen.
4. **Ausschlüsse & Guard-Integration:** Globale und gruppenspezifische Ausschlüsse von Maintainerr `3.34.0` werden von `MEDIA_SYNC_ENABLE_MAINTAINERR_GUARD` (Opt-in, Standard `false`) beachtet. Favoriten und Ausschlusslisten vor jeder scharfen Regel prüfen.

---

## 4. Optionale Jellyfin-Plugins & hardwareabhängiges Tuning

Plugins werden **nicht** gebündelt oder vorinstalliert. Repositories manuell unter *Jellyfin Dashboard → Plugins → Repositories* hinzufügen, im *Katalog* installieren und Jellyfin neu starten. Nach jedem Image-Update (`lscr.io/linuxserver/jellyfin:12.4ubu2604-ls65`) die ABI-Kompatibilität prüfen.

### Dokumentierte optionale Plugin-Repositories

| Plugin | Upstream-Repository | Manifest-URL | Dokumentierte Kompatibilität / Hinweise |
| :--- | :--- | :--- | :--- |
| **Intro Skipper** | https://github.com/intro-skipper/intro-skipper | `https://intro-skipper.org/manifest.json` | Versionsabhängiges Manifest (im Browser leer/Fehler — direkt in Jellyfin eintragen). Dokumentierte Voraussetzung: Jellyfin `12.0.0+` (`12.4.0+`) & Jellyfin-FFmpeg `7.1.3-1+` mit Chromaprint (gepinntes Image enthält `ffprobe 8.1.3-Jellyfin`). |
| **Moonbase** | https://github.com/Moonfin-Client/Plugin | `https://raw.githubusercontent.com/Moonfin-Client/Plugin/refs/heads/master/manifest.json` | Begleit-Plugin für Moonfin-Clients. Dokumentiert ab Jellyfin `10.10+`; exakte `12.4`-ABI-Passung vor Aktivierung im Katalog prüfen. |
| **SeerrFin** | https://github.com/varunaditya-plus/SeerrFin | `https://raw.githubusercontent.com/varunaditya-plus/SeerrFin/main/manifest.json` | Dokumentiert für Jellyfin `12.0+`, laufende Seerr-Instanz **und** Voraussetzung **File Transformation** (z. B. `https://www.iamparadox.dev/jellyfin/plugins/manifest.json`). |
| **Streamyfin** | https://github.com/streamyfin/jellyfin-plugin-streamyfin | `https://raw.githubusercontent.com/streamyfin/jellyfin-plugin-streamyfin/main/manifest.json` | Begleit-Plugin für Streamyfin-Clients (Builds für `10.11+` / `12.x`). Stabile Manifest-URL statt `manifest-unstable.json` bevorzugen und ABI im Katalog prüfen. |

> [!TIP]
> Drittanbieter-Plugins laufen mit vollen Rechten im Jellyfin-Prozess. Nur wirklich benötigte Plugins installieren und nach Updates fehlerhafte (*Malfunctioned*) Plugins entfernen.

### Hardwareabhängiges Jellyfin-Tuning (nur Opt-in)
- **VA-API / GPU-Transcoding:** Passendes Overlay wählen (`compose/gpu-intel.yml`, `compose/gpu-vaapi-generic.yml` oder `compose/gpu-nvidia.yml`). Codec-Flags (H.264/HEVC/10-bit/AV1), Low-Power-Encoding, Tone-Mapping und `EnableThrottling` hängen vollständig von GPU/Treiber ab — lokal unter *Dashboard → Wiedergabe → Transcoding* prüfen, keine fremden XMLs kopieren.
- **Trickplay- & Kapitelbilder:** CPU-, I/O- und Speicherbedarf wachsen mit der Bibliothek; bewusst pro Bibliothek aktivieren.
- **Low-RAM / Low-CPU:** `LibraryScanFanoutConcurrency=1` und `ParallelImageEncodingLimit=1` lassen sich über `scripts/jellyfin_config.py` (Dry-Run + `plan_sha256` + `0600`-Backup) setzen.
- **Optionaler `ffprobe`-Wrapper:** [templates/jellyfin/custom-cont-init.d/20-ffprobe-wrapper.sh.example](templates/jellyfin/custom-cont-init.d/20-ffprobe-wrapper.sh.example) wrappt `/usr/lib/jellyfin-ffmpeg/ffprobe` (im gepinnten `12.4ubu2604-ls65` vorhanden als `ffprobe 8.1.3-Jellyfin`) und begrenzt `-probesize` / `-analyzeduration` **nur, wenn diese Flags explizit übergeben werden** (Standard `50M` / `10M`, formatgeprüft; kein hartes `timeout`). Nach jedem Jellyfin-Update erneut testen.

---

Siehe auch: [FIRST_RUN.md](FIRST_RUN.md) · [FEATURES.de.md](FEATURES.de.md) · [SECURITY.md](SECURITY.md)
