# GitSync Container

A self-hosted GitHub backup manager with a responsive web dashboard. It can keep complete Git mirrors (all branches, tags and history), or regularly extract the latest repository source into a normal folder without keeping a ZIP. It also downloads every asset from the latest published GitHub Release.

## Storage layout

GitSync's repository database, source backups, Git mirrors and release assets are stored under:

```text
/var/lydsrv/Storage/gitsync/data/
├── gitsync.sqlite3
└── backups/<owner>/<repo>/
    ├── git-mirror.git/       # full-history mode
    ├── source/               # latest-source mode
    └── releases/latest/      # latest release assets
```

The separate deployment destination is `/var/lydsrv/Pods/<stack>/`. GitHub synchronisation never writes to this folder. Files are copied there only after an explicit **Push to Pods** action in the UI.

## Podman setup

1. Enable the host's Podman API socket for the account that owns the Pods:

   ```sh
   systemctl --user enable --now podman.socket
   ```

   The default rootless socket is `/run/user/1000/podman/podman.sock`. Change `PODMAN_SOCKET` in `.env` if the service account uses a different UID or socket path.

2. Create the host directories and prepare environment settings:

   ```sh
   sudo mkdir -p /var/lydsrv/Storage/gitsync/data /var/lydsrv/Pods
   cp .env.example .env
   ```

3. Edit `.env`. Set a long, unique `GITSYNC_ADMIN_PASSWORD`. Set `GITHUB_TOKEN` if you need private repository access or higher GitHub API limits.

4. Start the service:

   ```sh
   podman compose up -d --build
   ```

5. Open <http://localhost:8000>. The main page manages GitHub backups; **Manage Pods** opens the host deployment manager.

The Compose file mounts the exact host paths into the container, plus the Podman API socket. SELinux systems use `:Z` on the data and Pods bind mounts. Ensure the Podman socket is accessible to the container process and that the host directories are writable.

### Security warning

The Podman socket grants control over containers managed by that Podman user. Anyone with access to the socket can potentially start privileged containers or mount host paths. Pod management API routes require HTTP Basic authentication using `GITSYNC_ADMIN_USER` and `GITSYNC_ADMIN_PASSWORD`; if the password is unset, these routes remain locked. Use a strong secret and expose the web UI only on a trusted network (preferably behind a VPN or authenticated reverse proxy with TLS). Do not publish port 8000 directly to the public internet.

For a manual run, use the same mounts and environment as `compose.yaml`; the Compose deployment is the recommended setup.

## GitHub backups

- **Full Git history** stores a bare mirror containing branches, tags and commits.
- **Latest source** extracts the latest default-branch archive into a normal folder; no ZIP is retained.
- **Latest release** downloads every asset from the latest published GitHub Release. The previous release directory is replaced only after all new assets download successfully.
- Repository and release syncing are independent. The global interval can be overridden per repository, and each operation can be manually triggered.
- Private repositories use `GITHUB_TOKEN`; the token is read from the container environment and is not stored in SQLite or shown in the UI.

## Push to Pods

The **Push to Pods** page lists files from the latest local GitSync backup. Choose a destination stack and select the exact files to add or replace. The exception list accepts relative file or directory paths (one per line); matching paths are skipped, allowing local configuration and data to remain editable on the host.

For an existing stack, GitSync performs this sequence:

1. Stage and validate the selected source files without changing the running stack.
2. Bring the related Compose stack down.
3. Replace only selected files, leaving unselected files untouched.
4. Validate the resulting Compose YAML.
5. Build images and bring the stack up using `podman-compose up -d --build`.
6. If replacement, validation or the build/start operation fails, restore the previous versions of changed files and attempt to bring the previous stack back up.

A new destination stack must include one of `compose.yaml`, `compose.yml`, `docker-compose.yaml` or `docker-compose.yml`. Push is always manual; there is no automatic deployment after a GitHub sync.

## Pods manager

The **Running Pods** tab displays Podman pods and containers, lists Compose stacks found in `/var/lydsrv/Pods`, and provides Up/Build, Restart and Down actions. The **Compose & .env editor** supports:
- Direct editing of the complete Compose YAML document.
- Editing the parsed full Compose document as structured JSON, including services, networks, volumes, health checks and other Compose keys.
- Reading and editing the stack's `.env` file.

Changes to Compose and `.env` are saved to disk; use the stack controls or Push workflow to apply/rebuild them.

## Configuration

| Variable | Purpose |
|---|---|
| `GITHUB_TOKEN` | Optional GitHub token for private repositories and API rate limits |
| `SYNC_INTERVAL_MINUTES` | Initial global backup interval |
| `DATA_DIR` | Container data path; defaults to `/data` |
| `PODS_DIR` | Pods root inside container; defaults to `/var/lydsrv/Pods` |
| `PODMAN_SOCKET` | Host socket path mounted at `/run/podman/podman.sock` |
| `GITSYNC_ADMIN_USER` | Pod manager HTTP Basic username |
| `GITSYNC_ADMIN_PASSWORD` | Required password to unlock Pod manager routes |
| `GITSYNC_BIND_ADDRESS` | Host bind address for the web UI; defaults to `127.0.0.1` |

## API

- `GET /api/repos`, `POST /api/repos`, `PATCH /api/repos/{id}`, `DELETE /api/repos/{id}`
- `POST /api/repos/{id}/sync/{repository|release|all}`
- `GET /api/repos/{id}/logs`
- `GET /api/settings`, `PUT /api/settings`
- Pod manager routes under `/api/pods` (HTTP Basic authentication required)
- Interactive API docs: `/docs`

## Development and tests

```sh
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload
pytest
```

`DATA_DIR` defaults to `./data` in the application. `SYNC_INTERVAL_MINUTES` sets the initial global schedule when the database is first created. For Podman management in development, configure `PODS_DIR`, `PODMAN_HOST` and the admin credentials.
