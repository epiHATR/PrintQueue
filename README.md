# PrintQueue

A self-hosted Python/FastAPI document library and print-job manager. It uses SQLite for metadata, a mounted NAS directory for document storage, and CUPS for print scheduling.

## Features

- Admin bootstrap account configured through environment variables.
- Admin can create additional user and admin accounts.
- Users manage their own uploads and print jobs; administrators can see all users' jobs.
- Upload, download, rename and delete documents.
- Print dialog: copies, A4/Letter/Legal, portrait/landscape, simplex/duplex, monochrome/color request and page range.
- CUPS-backed print queue and cancellation.
- Configurable printer host/port through `.env`.
- NAS-backed persistent `/data` volume.

## Important printer note

The configured default is `192.168.3.191:9100` using CUPS' `socket://` backend. The container installs `printer-driver-brlaser` and attempts to select an MFC-L2710DW model automatically. The exact PPD/model availability depends on the Debian package version.

The MFC-L2710DW is a **monochrome** printer. The color selector is retained as a generic CUPS option but selecting color cannot make this device print in color.

If automatic model selection does not find the exact printer, inspect available models:

```bash
docker compose exec printqueue lpinfo -m | grep -i -E 'brlaser|2710'
```

Then set `PRINTER_MODEL` in `.env` to the model identifier (the first column from `lpinfo -m`) and recreate the container.

Do not accept the raw-queue fallback as production-ready for PDF/Office printing: a raw CUPS queue may pass file bytes without rendering/conversion or honoring options. Confirm a real PPD/model is selected before relying on print output.

## Requirements

- Docker Engine and Docker Compose plugin.
- A NAS share mounted on the Docker host (NFS/SMB mounted by the host is recommended).
- Network connectivity from the Docker host/container to `192.168.3.191:9100`.

## 1. Prepare NAS storage

Mount your NAS on the Docker host, for example:

```bash
sudo mkdir -p /mnt/nas/printqueue
# Mount your NFS or SMB share here using your normal host mount configuration.
```

The mount must be writable by the container. For a first test, verify:

```bash
touch /mnt/nas/printqueue/.write-test && rm /mnt/nas/printqueue/.write-test
```

The app stores uploads and its SQLite database under `/data`. Keep the NAS mount available before starting the container. SQLite on some network filesystems can have locking/latency problems; for production, consider keeping SQLite on local persistent storage and mounting only `/data/uploads` to NAS. This starter maps all `/data` to NAS for simplicity.

## 2. Configure

```bash
cp .env.example .env
```

Edit `.env`:
- Set a long random `APP_SECRET`.
- Set a strong `ADMIN_PASSWORD`.
- Set `NAS_PATH` to the host's mounted NAS path.
- Confirm `PRINTER_HOST=192.168.3.191` and `PRINTER_PORT=9100`.

Generate a secret:

```bash
openssl rand -hex 32
```

## 3. Start

```bash
docker compose up -d --build
docker compose logs -f printqueue
```

Open:

```text
http://<docker-host-ip>:8000
```

Sign in using `ADMIN_USERNAME` and `ADMIN_PASSWORD`.

## 4. Verify CUPS and printer

```bash
docker compose exec printqueue lpstat -r
docker compose exec printqueue lpstat -p
docker compose exec printqueue lpinfo -m | grep -i -E 'brlaser|2710'
```

Test TCP connectivity from inside the container:

```bash
docker compose exec printqueue bash -lc 'timeout 3 bash -c "</dev/tcp/192.168.3.191/9100"'
```

If the printer is reachable but CUPS selected the wrong model, set `PRINTER_MODEL` to the correct identifier from `lpinfo -m`, then:

```bash
docker compose up -d --build
```

## Change printer address

Edit `.env`:

```dotenv
PRINTER_HOST=192.168.3.191
PRINTER_PORT=9100
```

Then recreate:

```bash
docker compose up -d
```

The CUPS queue is configured during container startup.

## User management

Sign in as administrator and open **Users**. Create user accounts with passwords of at least 10 characters. Users see and manage only their own documents and jobs; administrators can see all users' jobs.

## Supported upload types

PDF, PNG, JPG/JPEG, TXT, DOC/DOCX and ODT. Office documents are converted to PDF using LibreOffice before printing. Images and PDFs are submitted to CUPS filters.

## Security and production checklist

This is a runnable starter, not a hardened multi-tenant production service.

Before exposing it beyond a trusted LAN:
- Put it behind HTTPS (reverse proxy or Cloudflare Tunnel with suitable access controls).
- Set `SESSION_HTTPS_ONLY=true` when HTTPS is terminated in front of the app.
- Add CSRF protection to all state-changing forms.
- Add rate limiting and account lockout to login.
- Add per-user storage quotas and retention policies.
- Restrict uploads further and scan them if users are untrusted.
- Back up SQLite and NAS data.
- Use local storage for SQLite if the NAS filesystem does not provide reliable SQLite locking.
- Confirm the selected CUPS driver/PPD and test duplex, paper size, orientation and page ranges with sample documents.
- Keep CUPS port 631 private; it is not published by default.

## Troubleshooting

```bash
docker compose logs --tail=200 printqueue
docker compose exec printqueue lpstat -t
docker compose exec printqueue lpoptions -p Brother_MFC_L2710DW -l
```

A CUPS job disappearing from `lpstat` is treated as completed by this initial implementation. For precise historical job accounting, configure CUPS job history retention and query its API/logs; this starter's status polling is intentionally lightweight.
