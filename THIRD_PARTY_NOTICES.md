# Third-Party Notices

Dieses Repository **enthält keine gebündelten Drittanbieter-Binärdateien, Themes, Patches oder Container-Images**.

Folgende externe Komponenten werden in `docker-compose.yml`, `compose/*.yml` oder Dokumentationen ausschließlich per Name/Image-Referenz angesprochen. Beim Herunterladen und Verwenden gelten jeweils die Lizenzbedingungen der entsprechenden Upstream-Projekte:

- **Jellyfin (`linuxserver/jellyfin` / Jellyfin Project)** — Medienserver-Container (nicht enthalten)
- **Beszel (`henrygd/beszel`, `henrygd/beszel-agent`)** — optionales Monitoring (nicht enthalten)
- **Dozzle (`amir20/dozzle`)** — optionaler Log-Viewer (nicht enthalten)
- **Socket Proxy (`wollomatic/socket-proxy`)** — optionaler Read-Only Docker-Socket-Proxy (nicht enthalten)
- **Diun (`crazymax/diun`)** — optionaler Update-Benachrichtigungsdienst (nicht enthalten)
- **Autoheal (`willfarrell/autoheal`)** — optionaler Container-Restart-Helfer (nicht enthalten)
- **Cloudflared (`cloudflare/cloudflared`)** — optionaler Tunnel-Client (nicht enthalten)
- **Tailscale (`tailscale/tailscale`)** — optionaler VPN-Client (nicht enthalten)
- **code-server (`linuxserver/code-server`)** — optionaler Browser-Editor (nicht enthalten)
- **Python Alpine (`python:3.12-alpine`)** — optionales Runtime-Image für den Thermal-Limiter (nicht enthalten)
- **Externe CLI-Werkzeuge (optional lokal installiert):** Docker / Docker Compose, `ffmpeg`/`ffprobe`, `rclone`

Die exakten Lizenztexte dieser Upstream-Projekte werden hier nicht eingebettet und ausdrücklich **nicht unterstellt**. Bitte prüfe die Lizenzbedingungen direkt in den jeweiligen Upstream-Repositories, falls du Images weiterverteilst oder kommerziell einsetzt.
