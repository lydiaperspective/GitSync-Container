# GitSync Container

A self-hosted GitHub backup manager with a responsive web dashboard. It can keep complete Git mirrors (all branches, tags and history), or regularly extract the latest repository source into a normal folder without keeping a ZIP. It also downloads every asset from the latest published GitHub Release.

## Run with Podman Compose

```sh
cp .env.example .env
# Set GITHUB_TOKEN in .env if you need private repository access or higher API limits.
podman compose up -d --build
```

Open <http://localhost:8000>. The Compose file mounts `./data` into `/data`; SQLite configuration and backups persist there. Use the `:Z` mount option on SELinux systems. To run without Compose:

```sh
podman build -t gitsync -f Containerfile .
podman run -d --name gitsync -p 8000:8000 -v ./data:/data:Z -e GITHUB_TOKEN=your-token gitsync
```

Create a fine-grained GitHub token with read access to repository contents and metadata for the repositories you want to back up. Supply it through the `GITHUB_TOKEN` environment variable; it is not stored in SQLite or shown in the dashboard. Without a token, public repositories work subject to GitHub's unauthenticated API limits. Rate limit errors and retry times are recorded in activity logs.

## Backup layout

```text
data/
├── gitsync.sqlite3
└── backups/<owner>/<repo>/
    ├── git-mirror.git/             # history mode: bare mirror, branches and tags
    ├── source/                     # source mode: extracted source tree
    └── releases/latest/             # every asset and release.json metadata
```

Only the active mode's source path is created (`git-mirror.git` or `source`). Existing backups are retained if a repository is removed from the dashboard. In source mode, GitHub's generated archive is held in memory and unpacked directly to a staging directory; no ZIP is kept. The previous source folder or release asset directory is replaced only after the new content has downloaded and passed validation. If a download fails, the previous backup remains available.

Repository/source and release syncing have separate switches, schedules and manual triggers. A global interval is configured in the dashboard; each repository can override it. The scheduler checks every 15 seconds and runs due enabled sync types independently. Intervals are in minutes.

## API

- `GET /api/repos`, `POST /api/repos`, `PATCH /api/repos/{id}`, `DELETE /api/repos/{id}`
- `POST /api/repos/{id}/sync/{repository|release|all}`
- `GET /api/repos/{id}/logs`
- `GET /api/settings`, `PUT /api/settings`
- Interactive API docs: `/docs`

## Development

```sh
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload
pytest
```

`DATA_DIR` defaults to `./data`; `SYNC_INTERVAL_MINUTES` sets the initial global schedule when the database is first created.
