# Third-Party Notices

This repository **does not bundle third-party binaries, themes, patches, or container images**.

The following external components are referenced solely by name/image tag in `docker-compose.yml`, `compose/*.yml`, or documentation. When pulled and used, each component remains subject to its respective upstream license:

- **Jellyfin (`linuxserver/jellyfin` / Jellyfin Project)** — media server container (not bundled)
- **Beszel (`henrygd/beszel`, `henrygd/beszel-agent`)** — optional monitoring (not bundled)
- **Dozzle (`amir20/dozzle`)** — optional log viewer (not bundled)
- **Socket Proxy (`wollomatic/socket-proxy`)** — optional read-only Docker socket proxy (not bundled)
- **Diun (`crazymax/diun`)** — optional update notification service (not bundled)
- **Autoheal (`willfarrell/autoheal`)** — optional container restart helper (not bundled)
- **Cloudflared (`cloudflare/cloudflared`)** — optional tunnel client (not bundled)
- **Tailscale (`tailscale/tailscale`)** — optional VPN client (not bundled)
- **code-server (`linuxserver/code-server`)** — optional browser IDE (not bundled)
- **Python Alpine (`python:3.12-alpine`)** — optional runtime image for the thermal limiter (not bundled)
- **Optional locally installed CLI tools:** Docker / Docker Compose, `ffmpeg`/`ffprobe`, `rclone`

Exact upstream license texts are not embedded here and are explicitly **not assumed**. Verify the license terms directly in each upstream repository if you redistribute images or deploy commercially.
