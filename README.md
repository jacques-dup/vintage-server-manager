# Vintage Story server image

The dedicated server and the manager, in one image. 
`compose.yaml` here runs it on the machine you are
sitting at, on `127.0.0.1` only.

```bash
cp .env.example .env
# set ADMIN_PASSWORD
docker compose up -d --build
```

Manager: `http://127.0.0.1:8790`. The page shows the address and port to give
players. Here that is `127.0.0.1` plus `GAME_PORT`, because the port is
published on this computer only. The homelab stack shows `LAN_IP:42420`, and
`PLAYER_ADDRESS` adds a DNS name beside it. Game, from a client on this same
computer: `127.0.0.1:42420`. The world is the Docker volume `vintagestory-data`. Stop
with `docker compose stop` (that saves). `docker compose down` keeps the
volume. `docker compose down -v` deletes the world.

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
| GET | `/healthz` | no | `{"ok":true,"game":"<state>"}`. The homelab stack's health check calls this. It reports that the manager is answering and the current game state. `ready` on `/api/status` is the "players can join" flag. |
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

