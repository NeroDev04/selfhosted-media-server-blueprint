# Checklisten für die Ersteinrichtung (Bazarr, Seerr, Maintainerr & optionale Jellyfin-Plugins)

English: [SERVICE_SETUP.md](SERVICE_SETUP.md)

Diese Anleitung deckt die übrigen optionalen Dienste ab, die beim Erstsetup bewusst manuell (oder streng opt-in) bleiben, weil sie persönliche Anmeldungen, eigene Provider-Konten, Richtlinienentscheidungen oder hardwareabhängige Einstellungen erfordern.

> [!NOTE]
> Es werden weder Untertitel-Provider, Indexer, Usenet-Zugänge, Benutzerkonten noch destruktive Löschregeln oder Drittanbieter-Plugin-Binaries mitgeliefert oder automatisch aktiviert.

---

## 1. Bazarr (`--profile media-management`, gepinnt `v1.6.3-ls378`)

### Optionale Basiskopplung & sichere provider-freie Defaults per API
- Standardmäßig bleibt Bazarr in `scripts/bootstrap_stack.py` komplett manuell (`bazarr_link=false`, `bazarr_defaults=false`).
- **`--bazarr-link`** (ebenfalls als `bazarr_link` über `scripts/web_panel.py --enable-apply` verfügbar) verknüpft **ausschließlich** interne `Radarr`/`Sonarr`-Hosts, Ports, Base-URL, SSL-Flag und API-Key (0 Untertitel-Provider, 0 Sprachprofile, keine Auth-Änderungen, secret-freies `0600`-Backup vor Änderung, Readback-Prüfung per `GET`, nur unveränderte Defaults):
  ```bash
  python3 scripts/bootstrap_stack.py --env-file .env --loopback --profiles media-management --bazarr-link --dry-run
  python3 scripts/bootstrap_stack.py --env-file .env --loopback --profiles media-management --bazarr-link --apply --yes
  ```
- **`--bazarr-defaults`** (separates Opt-in, ebenfalls als `bazarr_defaults` über `scripts/web_panel.py --enable-apply` verfügbar) prüft/setzt streng provider-freie Container-Defaults unter `general` (live geprüft auf `v1.6.3-ls378`: `auto_update=false`, damit gepinnte Docker-Images sich nicht selbst aktualisieren, sowie idempotente Prüfungen für `utf8_encode=true`, `use_embedded_subs=true`, `embedded_subs_show_desired=true`, `use_scenename=true`, `adaptive_searching=true`, `subfolder=current`, `skip_hashing=false`; 0 Provider, 0 Sprachprofile, keine Auth-Änderungen, `0600`-Backup, GET-Readback, bestehende Nutzerwerte bleiben unberührt):
  ```bash
  python3 scripts/bootstrap_stack.py --env-file .env --loopback --profiles media-management --bazarr-defaults --dry-run
  python3 scripts/bootstrap_stack.py --env-file .env --loopback --profiles media-management --bazarr-defaults --apply --yes
  ```
- Optionales `--discover-keys` liest `auth.apikey` aus `<CONFIG_DIR>/bazarr/config/config.yaml` mit vollständiger `O_NOFOLLOW`-Prüfung nur dann, wenn `--bazarr-link` oder `--bazarr-defaults` explizit aktiv ist (manuelles `BAZARR_API_KEY` in `.env` gewinnt immer).

### Manuelle Checkliste (Richtlinien, Provider & nicht-`general`-Bereiche)
1. **API-Key & Authentifizierung:** Authentifizierung passend zur lokalen Erreichbarkeit prüfen (`BIND_ADDRESS=127.0.0.1` beibehalten, außer hinter einem abgesicherten Reverse-Proxy). Den API-Key findest du unter *Settings → General → Security*.
2. **Sprachen & Profil:** Unter *Settings → Languages* nur benötigte Sprachen aktivieren und ein neutrales Sprachprofil anlegen (bevorzugte Sprache plus optionale Forced-/Zweitsprache samt Cutoff passend zum eigenen Bedarf). `single_language` (Default `false`) und `serie_default_enabled` / `movie_default_enabled` (Default `false`) bewusst festlegen.
3. **Treffer-Scores & Upgrades:** `minimum_score` (Default `90`), `minimum_score_movie` (Default `70`), `upgrade_subs` (`true`), `upgrade_manual` (`true`), `wanted_search_frequency` (`6` h) und `wanted_search_frequency_movie` (`6` h) prüfen, um Provider nicht unnötig zu belasten.
4. **Eingebettete Untertitel & Formate:** `parse_embedded_audio_track` (Default `false`), `ignore_pgs_subs` / `ignore_vobsub_subs` / `ignore_ass_subs` (Default `false`) sowie `embedded_subs_show_desired` / `use_embedded_subs` gezielt prüfen.
5. **Radarr/Sonarr-Sync & Anti-Captcha (eigene UI-Bereiche, nicht in `general`):** `only_monitored`, `full_update`, `exclude_season_zero`, `use_ffprobe_cache` und etwaige `anticaptcha`-Konten individuell in der Bazarr-UI konfigurieren.
6. **Untertitel-Provider:** Nur eigene autorisierte Provider-Konten/Keys unter *Settings → Providers* eintragen.

---

## 2. Seerr (`--profile requests`, gepinnt `v3.5.2`, ungepatchtes Upstream)

Seerr bleibt ungepatcht und verlangt zuerst eine persönliche Jellyfin-Admin-Erstanmeldung, bevor API-Key oder Einstellungen existieren — daher bewusst **keine** API-Automatisierung (`0` mutierende Seerr-Bootstrap-Routen).

1. **Erstanmeldung & Login-Modi:** `http://127.0.0.1:5055` öffnen und mit dem eigenen Jellyfin-Admin-Konto anmelden. **Zuerst mindestens eine Jellyfin-Bibliothek anlegen** — der Seerr-Wizard setzt sie zum Abschluss voraus. Bewusst zwischen `mediaServerLogin` (Jellyfin-Login) und `localLogin` (lokale Passwörter — nur bei Bedarf aktivieren) wählen.
2. **Rollen & `defaultPermissions` (Least-Privilege):** Unter *Settings → Users* **keine** breiten fremden `defaultPermissions`-Bitmasken blind übernehmen. Ohne Auto-Approval, Request-Verwaltung oder Admin-Rechte starten und Berechtigungen gezielt pro Benutzer freischalten.
3. **Teilrequests & Specials:** *Partial Requests* (`partial_requests_enabled`) ist auf Seerr `v3.5.2` upstream bereits `true`, damit Nutzer einzelne Staffeln statt ganzer Serien anfragen können (bei Abweichung prüfen). `enableSpecialEpisodes=false` belassen, sofern Staffel-`0`-Specials nicht aktiv gepflegt werden.
4. **Sprache & Regionen:** UI-Sprache, *Discover Region* und *Streaming Region* (z. B. `DE` oder eigene Region) unter *Settings → General* setzen.
5. **Radarr / Sonarr verbinden:** `http://radarr:7878` und `http://sonarr:8989` mit eigenem Standard-Qualitätsprofil, Root-Ordner (`/data/media/movies` / `/data/media/tv`), `enableSeasonFolders`, konservativer `minimumAvailability` (z. B. `released`), `tagRequests=false` (außer Anfragende sollen bewusst getaggt werden) und bewusster Wahl bei **Enable Automatic Search** (UI-Gegenstück zu `preventSearch` — nur aktivieren, wenn direkt bei Freigabe gesucht werden soll) eintragen. *(Hinweis: In Sonarr das Upstream-Label `Allowed Hosts` bewusst nicht übersetzen oder patchen.)*
6. **Optionaler Webhook (SSRF- & Secret-Hygiene):** Nur vertrauenswürdige lokale/HTTPS-Ziele eintragen, einen eigenen Auth-Header/Secret außerhalb von Git hinterlegen und nur die benötigten Event-Bits (`types`-Bitmaske) aktivieren.
7. **API-Key (optional):** Nur erzeugen, wenn `media-sync` für Anfrage-/Retention-Integration genutzt wird (`SEERR_API_KEY` in `0600`-`.env`).

---

## 3. Maintainerr (`--profile retention`, gepinnt `3.34.0`)

Maintainerr erstellt **niemals** automatisch destruktive Löschregeln. Medien bleiben standardmäßig schreibgeschützt gemountet (`/data/media:ro,rslave`). Ein rein dokumentierendes, anonymisiertes Referenzschema liegt unter [templates/maintainerr/conservative-rule-reference.example.json](templates/maintainerr/conservative-rule-reference.example.json) (Übersicht: [templates/maintainerr/README.md](templates/maintainerr/README.md)).

1. **Verbindungen:** Jellyfin (`http://jellyfin:8096`), Radarr (`http://radarr:7878`), Sonarr (`http://sonarr:8989`) und optional Seerr (`http://seerr:5055`) verbinden.
2. **Erst trocken testen:** Regeln immer zuerst im Vorschau-/Testmodus prüfen, bevor eine Collection-Aktion aktiviert wird.
3. **Wichtige Regel-/Collection-Flags:**
   - **`arrAction`:** Steuert die Aktion in Radarr/Sonarr nach Ablauf (z. B. Unmonitor statt sofortiger Dateilöschung). Zuerst nicht-destruktive Optionen nutzen.
   - **`deleteAfterDays`:** Eine Karenzzeit (z. B. `7` Tage) vor Ausführung einplanen.
   - **`forceSeerr`:** Entfernt/bereinigt zugehörige Seerr-Anfragen beim Löschen. Standardmäßig `false` belassen, außer das ist ausdrücklich gewünscht.
   - **`visibleOnHome` / `visibleOnRecommended`:** Standardmäßig **aus (`0` / `false`)** lassen, damit temporäre Aufräum-Collections die Startseiten nicht überladen.
   - **`listExclusions` / `keepLogsForMonths`:** Ausschlusslisten aktiv lassen und Logs (z. B. `6` Monate) zur Nachvollziehbarkeit vorhalten.
4. **Ausschlüsse & Guard-Integration:** Globale und gruppenspezifische Ausschlüsse von Maintainerr `3.34.0` werden von `MEDIA_SYNC_ENABLE_MAINTAINERR_GUARD` (Opt-in, Standard `false`) beachtet. Favoriten und Ausschlusslisten vor jeder scharfen Regel prüfen (generisches Tag-Muster wie `["keep", "favorite", "protected"]`).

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
- **Low-RAM / Low-CPU:** `LibraryScanFanoutConcurrency=1` und `ParallelImageEncodingLimit=1` lassen sich über `scripts/jellyfin_config.py` (Dry-Run + `plan_sha256` + `0600`-Backup + GET-Readback) setzen.
- **Optionale Resume- & Metrik-Keys (`scripts/jellyfin_config.py`):** `MinResumePct` (Upstream-Default `5`), `MaxResumePct` (Default `90`, `0 <= MinResumePct < MaxResumePct <= 100`), `MinResumeDurationSeconds` (Default `300`, Bereich `0..86400`) und `EnableMetrics` (Default `false`). Alle Werte bleiben unverändert, sofern sie nicht ausdrücklich im lokalen JSON-Profil stehen.
- **Individuelle Bibliotheks- & Wiedergabe-Optionen (manuelle Checkliste — kein blindes Überschreiben):** `LocalMetadataReaderOrder` (z. B. Filme mit lokalem NFO-Reader vs. Serien mit `DisabledLocalMetadataReaders`), `SaveSubtitlesWithMedia`, `RequirePerfectSubtitleMatch`, `AllowEmbeddedSubtitles`, `SaveLocalMetadata`, `Chapter`-Extraktion, `AutomaticRefreshIntervalDays` und `SubtitleFetcherCount` gezielt pro Bibliothek unter *Dashboard → Bibliotheken* festlegen. Hardwareabhängige Werte (`EnableSegmentDeletion`, `EncodingThreadCount`, `TranscodingTempPath`, `MALLOC_TRIM_THRESHOLD_`) bleiben strikt individuell.
- **Optionaler `ffprobe`-Wrapper:** [templates/jellyfin/custom-cont-init.d/20-ffprobe-wrapper.sh.example](templates/jellyfin/custom-cont-init.d/20-ffprobe-wrapper.sh.example) wrappt `/usr/lib/jellyfin-ffmpeg/ffprobe` (im gepinnten `12.4ubu2604-ls65` vorhanden als `ffprobe 8.1.3-Jellyfin`) und begrenzt `-probesize` / `-analyzeduration` **nur, wenn diese Flags explizit übergeben werden** (Standard `50M` / `10M`, formatgeprüft; kein hartes `timeout`). Nach jedem Jellyfin-Update erneut testen.

---

Siehe auch: [FIRST_RUN.md](FIRST_RUN.md) · [FEATURES.de.md](FEATURES.de.md) · [SECURITY.md](SECURITY.md)
