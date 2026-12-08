# TianBao Qdrant deployment

This directory is optional. The current server does **not** have Docker
installed, so TianBao uses Qdrant Local (`QdrantClient(path=...)`) by default.
The compose file is provided for a future host with Docker.

## Pinned service

- Image: `qdrant/qdrant:v1.20.2`
- HTTP: `127.0.0.1:6333`
- gRPC: `127.0.0.1:6334`
- Data: `./qdrant_storage` (git-ignored)

It binds to loopback only. Do not expose these ports directly to the LAN or
Internet without an authenticated reverse proxy/firewall.

## Start / inspect / stop

```bash
cd deploy/memory
docker compose up -d
docker compose ps
docker compose logs -f --tail=100 qdrant
curl -fsS http://127.0.0.1:6333/healthz
docker compose down
```

`docker compose down` keeps the storage directory. Do not add `-v` unless you
intentionally want to delete the index. SQLite remains authoritative, so an
index can be rebuilt from the outbox.

## Switch TianBao to the server

With the compose service running:

```bash
export TIANBAO_QDRANT_URL=http://127.0.0.1:6333
export TIANBAO_QDRANT_COLLECTION=tianbao_memories
unset TIANBAO_QDRANT_LOCAL_PATH
```

If authentication is enabled, set `TIANBAO_QDRANT_API_KEY` in the process
environment or `deploy/memory/.env` (git-ignored). Never commit tokens.

## Mode precedence

`VectorMemoryConfig` is the single source of truth:

- `TIANBAO_QDRANT_MODE=http`: requires `TIANBAO_QDRANT_URL`.
- `TIANBAO_QDRANT_MODE=local`: uses the Local path even if a URL is present.
- `auto`: URL wins when configured, otherwise Local.

Run the read-only preflight before starting the Worker:

```bash
/home/student_server/.venvs/tianbao-memory/bin/python \
  scripts/memory_vector_preflight.py
```

It checks dependencies, model path, SQLite schema/outbox, and Qdrant readiness.
HTTP mode performs a real read-only `get_collections`; Local mode only checks
the filesystem so it does not take the Local storage file lock.

## No-Docker fallback

The official Qdrant release provides standalone Linux binaries. They are not
installed in this repository or on the current server. If you choose that path,
verify the official release checksum, extract into a user-owned tool directory,
bind it to `127.0.0.1`, and use a dedicated storage directory. Do not bind it to
the LAN or replace the existing services. The current verified integration is
Qdrant Local; real HTTP integration remains pending until a server is available.
