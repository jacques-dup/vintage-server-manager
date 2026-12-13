# vintage-server-manager

Vintage Story dedicated server and a web manager, in one image. Unofficial.
A published tag already contains the dedicated server for that version. A
build from this repository downloads it from Anego Studios. The wrapper here
is MIT.

The manager is one page for the console, mods, `serverconfig.json`, and the
whitelist. The world lives in a volume at `/data`. The image is `linux/amd64`.
The tag is the game version, and it has to match the client.

![Manager page showing the running server, the console, and serverconfig.json](docs/manager.jpg)

## Run a published image

```bash
docker run -d --name vintage-server-manager \
  --restart unless-stopped \
  --stop-timeout 90 \
  --memory 2g \
  -p 127.0.0.1:42420:42420/tcp \
  -p 127.0.0.1:42420:42420/udp \
  -p 127.0.0.1:8790:8790 \
  -e ADMIN_PASSWORD=change-me \
  -e PLAYER_ADDRESS=127.0.0.1 \
  -v vintagestory-data:/data \
  ghcr.io/jacques-dup/vintage-server-manager:1.22.7
```

Manager:
`http://127.0.0.1:8790`. Game, from this computer: `127.0.0.1:42420`.

`127.0.0.1` keeps both ports off the LAN. To let other machines connect,
publish the ports without that address and set `PLAYER_ADDRESS` to the host
you tell players (an IP or a DNS name).

`--stop-timeout 90` matters. On SIGTERM the process sends `/stop` and waits
for the save. Docker's default 10 second stop kills the game first.

`docker stop` and `docker compose stop` keep the volume. Removing the
container keeps it too. `docker volume rm vintagestory-data` deletes the world.

```yaml
services:
  vintagestory:
    image: ghcr.io/jacques-dup/vintage-server-manager:1.22.7
    restart: unless-stopped
    stop_grace_period: 90s
    mem_limit: 2g
    ports:
      - "127.0.0.1:42420:42420/tcp"
      - "127.0.0.1:42420:42420/udp"
      - "127.0.0.1:8790:8790"
    volumes:
      - vintagestory-data:/data
    environment:
      ADMIN_PASSWORD: change-me
      PLAYER_ADDRESS: 127.0.0.1
      PUBLISH_PORT: "42420"

volumes:
  vintagestory-data:
```

## Tags

| Tag | Image contains |
| --- | --- |
| `1.22.7` | That Vintage Story server build. |
| `latest` | The newest published release. |

A Git tag `v1.22.7` builds that image and opens a GitHub Release whose notes
have the `docker pull` line. `v1.22.7-r2` rebuilds the wrapper for the same
server version and tags the image `1.22.7-r2` and `1.22.7`.

## Ports

| Container | Use |
| --- | --- |
| `42420/tcp`, `42420/udp` | Game. |
| `8790/tcp` | Manager. |

## Volume

`/data` holds the world, `Mods/*.zip`, `serverconfig.json`, and the whitelist
and ban lists. The entrypoint chowns that directory to `PUID:PGID` and then
drops to that user.

## Environment

| Name | Default | Role |
| --- | --- | --- |
| `ADMIN_PASSWORD` | empty | Manager password. Empty: the manager returns 503 and refuses logins. |
| `SERVER_PASSWORD` | empty | Join password, written into `serverconfig.json` the first time that file is created. |
| `PUID` / `PGID` | `1000` / `1000` | User and group after `/data` is claimed. |
| `TZ` | unset (UTC) | Passed through to the game. The image includes tzdata. |
| `PLAYER_ADDRESS` | empty | Comma-separated hosts the manager shows to players. A port is added unless the value already has `:port`. |
| `LAN_IP` | empty | One more host, shown the same way. |
| `PUBLISH_PORT` | port from `serverconfig.json`, or `42420` | Port written next to those hosts. |
| `MANAGER_PORT` | `8790` | Port the manager listens on inside the container. The published host port can differ. |

`VS_VERSION` and `VS_CHANNEL` are build args. Changing them means a new
image. `VS_CHANNEL` is `stable` or `unstable` (the index at
`api.vintagestory.at`).

## Build this repository

`Dockerfile` is the image. `src/` is the manager and the script that downloads
the server during build. `compose.yaml` builds and runs a checkout, on
`127.0.0.1`, and keeps the Compose project name `vintagestory-local` so an
existing volume stays attached.

```bash
cp .env.example .env
# set ADMIN_PASSWORD
docker compose up -d --build
```

`docker compose stop` saves and stops. `docker compose down` keeps the volume.
`docker compose down -v` deletes the world.

```bash
docker build -t vintage-server-manager:1.22.7 .
docker build --build-arg VS_VERSION=1.22.8 -t vintage-server-manager:1.22.8 .
```

Pushes to `main` and pull requests build the image. A version tag publishes it.

## Publish a version

```bash
git tag v1.22.7
git push origin v1.22.7
```

The Release workflow builds `linux/amd64`, pushes
`ghcr.io/jacques-dup/vintage-server-manager:1.22.7` and `:latest`, and creates the GitHub
Release when that tag does not already have notes. The same tag pattern with
`-r2` (`v1.22.7-r2`) republishes the wrapper.

Docker Hub is included when the GitHub repository has a variable
`DOCKERHUB_USERNAME` (Hub user or organization) and a secret
`DOCKERHUB_TOKEN`. The Hub image is `<DOCKERHUB_USERNAME>/vintage-server-manager` with
the same tags. With both unset, the workflow pushes to GHCR.

The workflow tries to mark the GHCR package public. If that step warns, open
the package under the repository's Packages tab and set the visibility to
public. A private package answers other accounts with 403.

Actions → Release → Run workflow builds a chosen version and channel without
creating a Git tag. Use that for an unstable server build.

## Auth

One shared password, `ADMIN_PASSWORD`. `POST /login` with
`{"password":"..."}` compares it in constant time. A match creates a random
token, keeps it in the process memory, and sets:

```
Set-Cookie: vsess=<token>; HttpOnly; SameSite=Strict; Path=/
```

The browser sends that cookie on later requests to this origin. Page script
cannot read it. `SameSite=Strict` keeps it off requests that started on
another site.

The server drops the session **12 hours** after login. The cookie has no
`Max-Age`, so closing the browser drops it sooner. Restarting the container
drops every session, because the token list is only in memory. `POST /logout`
deletes the token and clears the cookie.

Eight wrong passwords in five minutes returns `429` until that window passes.
An empty `ADMIN_PASSWORD` returns `503` and the manager refuses logins.

`GET /`, `GET /index.html`, `GET /healthz`, `POST /login`, and `POST /logout`
do not require the cookie. Every `/api/...` route does. A missing or expired
cookie returns `401` with `{"error":"login"}`.

## HTTP API

JSON in and out. Request bodies are at most 100 KB. The game states are
`starting`, `running`, `stopping`, and `stopped`.

| Method | Path | Auth | What it does |
| --- | --- | --- | --- |
| GET | `/` | no | The manager page. |
| GET | `/healthz` | no | `{"ok":true,"game":"<state>"}`. Reports that the manager is answering and the current game state. `ready` on `/api/status` is the "players can join" flag. |
| POST | `/login` | no | Body `{"password"}`. Sets `vsess` on success. |
| POST | `/logout` | no | Clears `vsess`. |
| GET | `/api/status` | yes | Game state, `ready` (the server has logged "Dedicated Server now running"), image version, installed zip count, whether a join password is set, `AdvertiseServer`, whitelist mode, the game port, and `players` (the address:port values the page tells you to send). |
| GET | `/api/log?after=<n>` | yes | Console lines after cursor `n`, plus the new cursor, state, `ready`, and version. The buffer keeps the last 500 lines. |
| POST | `/api/command` | yes | Body `{"line"}`. One console line, 300 characters or fewer, written to the game. A missing leading `/` is added. The game must be running. |
| POST | `/api/game/start` | yes | Starts the server again. The container was already up. |
| POST | `/api/game/stop` | yes | Sends `/stop` so the game saves and exits. The container stays up. |
| POST | `/api/game/restart` | yes | Sends `/stop`, then starts the server again. |
| GET | `/api/mods/installed` | yes | Zip files in `/data/Mods`: `filename` and `bytes`. |
| GET | `/api/mods/search?text=` | yes | ModDB search. At least 2 characters. Up to 20 mods: id, name, summary, side, author, downloads. |
| GET | `/api/mods/detail?id=` | yes | One mod's releases, newest first, up to 15. Each has `releaseid`, `filename`, `modversion`, `tags`, `downloads`. |
| POST | `/api/mods/install` | yes | Body `{"modid","releaseid"}`. Downloads that release's zip from the Vintage Story mod site into `/data/Mods`. Refuses anything that is not a zip, is over 200 MB, or is already present. The game loads it on the next restart. |
| POST | `/api/mods/remove` | yes | Body `{"filename"}`. Deletes that zip from `/data/Mods`. The name must be a single `.zip` filename. The game unloads it on the next restart. |
| GET | `/api/config` | yes | The text of `serverconfig.json` (server and world settings) and whether the game is stopped. |
| POST | `/api/config` | yes | Body `{"text"}`. Replaces `serverconfig.json` with that JSON object. Refuses while the game is running, because the process rewrites the file on exit and only reads it on start. |
| GET | `/api/access` | yes | Whitelist and ban list: name, account id, reason, and until. |
| POST | `/api/access` | yes | Body `{"list":"whitelist" or "banned","action":"add" or "remove","name","reason"}`. While the game is running this sends `/whitelist` or `/ban` / `/unban`. While it is stopped this edits `Playerdata/playerswhitelisted.json` or `playersbanned.json`. |

Other status codes: `400` for a bad command, body, or download; `404` for an unknown route or a missing release or zip; `409` when that zip is already installed; `502` when the mod site fails.
