# Third-Party Notices & Upstream Links

This repository **does not bundle third-party binaries, themes, UI patches, quality-profile YAMLs, or container images**.

The following external projects are referenced solely by name/image tag in `docker-compose.yml`, `compose/*.yml`, or documentation. When pulled and used, each remains subject to its own upstream license. Verify exact license terms directly in each upstream repository before redistributing images or deploying commercially:

| Project | Image Reference | Official Documentation |
| :--- | :--- | :--- |
| Jellyfin (LinuxServer) | `lscr.io/linuxserver/jellyfin` | https://jellyfin.org/docs/ |
| SABnzbd (LinuxServer) | `lscr.io/linuxserver/sabnzbd` | https://sabnzbd.org/wiki/ |
| Prowlarr (LinuxServer) | `lscr.io/linuxserver/prowlarr` | https://wiki.servarr.com/prowlarr |
| Radarr (LinuxServer) | `lscr.io/linuxserver/radarr` | https://wiki.servarr.com/radarr |
| Sonarr (LinuxServer) | `lscr.io/linuxserver/sonarr` | https://wiki.servarr.com/sonarr |
| Bazarr (LinuxServer) | `lscr.io/linuxserver/bazarr` | https://wiki.bazarr.media/ |
| Seerr | `ghcr.io/seerr-team/seerr` | https://docs.seerr.dev/ |
| Maintainerr | `ghcr.io/maintainerr/maintainerr` | https://docs.maintainerr.info/ |
| Recyclarr | `ghcr.io/recyclarr/recyclarr` | https://recyclarr.dev/ |
| Beszel & Agent | `henrygd/beszel`, `henrygd/beszel-agent` | https://beszel.dev/ |
| Dozzle | `amir20/dozzle` | https://dozzle.dev/ |
| Socket Proxy | `wollomatic/socket-proxy` | https://github.com/wollomatic/socket-proxy |
| Diun | `crazymax/diun` | https://crazymax.dev/diun/ |
| Autoheal | `willfarrell/autoheal` | https://github.com/willfarrell/docker-autoheal |
| Cloudflared | `cloudflare/cloudflared` | https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/ |
| Tailscale | `tailscale/tailscale` | https://tailscale.com/kb/ |
| Caddy | `caddy` | https://caddyserver.com/docs/ |
| code-server (LinuxServer) | `lscr.io/linuxserver/code-server` | https://coder.com/docs/code-server |
| Python Alpine | `python:3.12.16-alpine` (OCI index digest pinned) | https://hub.docker.com/_/python |

Optional locally installed CLI tools (not bundled): Docker / Docker Compose, `ffmpeg`/`ffprobe`, `rclone`.
Exact upstream license texts are not embedded here and are explicitly **not assumed**.
