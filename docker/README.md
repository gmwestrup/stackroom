# Stackroom, Docker edition

Runs next to your files on a NAS or any Docker host, and opens in your browser on port `8790`.

```bash
# change the book paths in docker-compose.yml first
docker compose up -d --build
```

Then open `http://YOUR-SERVER:8790`, and add yourself under **People** before others can reach it.

| File | Purpose |
|---|---|
| `docker-compose.yml` | Builds the image from this folder and starts it |
| `docker-compose.host.yml` | The same on the host's own network, for a NAS where the page doesn't open |
| `docker-compose.portainer.yml` | For a Portainer stack. Uses the ready-made image, so nothing else from this folder is needed |
| `Dockerfile`, `requirements.txt` | What goes into the image. `CONVERT=1` adds Calibre's converter |
| `app/` | The app, identical to the Windows edition's |

- `:ro` at the end of a book folder's line means read-only. Take it off only for a library where you want file changes.
- `/config` holds the database, covers and saved keys. Back it up, and keep it private.
- Never open the port to the internet.

Everything else: <https://github.com/gmwestrup/stackroom>
