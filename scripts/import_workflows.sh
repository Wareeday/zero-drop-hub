#!/usr/bin/env bash
# Imports + activates the n8n workflows inside the running container (Linux / macOS / WSL / Git Bash).
set -euo pipefail
docker compose exec -T n8n n8n import:workflow --separate --input=/workflows
docker compose exec -T n8n n8n update:workflow --all --active=true \
  || echo ">> Could not auto-activate. Open http://localhost:5678, open each workflow and flip the Active switch."
docker compose restart n8n
echo "Done. Webhooks live at http://localhost:5678/webhook/{crm-lead-enrichment,photo-pdf-to-listing,reply-optout}"
