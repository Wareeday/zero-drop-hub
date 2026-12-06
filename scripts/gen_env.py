#!/usr/bin/env python3
"""Create .env from .env.example with strong random secrets. Never overwrites an existing .env."""
import pathlib
import secrets

root = pathlib.Path(__file__).resolve().parent.parent
target, example = root / ".env", root / ".env.example"
if target.exists():
    raise SystemExit(".env already exists, leaving it untouched.")
generated = {"WEBHOOK_SECRET": secrets.token_hex(32), "HUB_API_KEY": secrets.token_hex(24),
             "N8N_ENCRYPTION_KEY": secrets.token_hex(24)}
lines = []
for line in example.read_text().splitlines():
    key = line.split("=", 1)[0]
    lines.append(f"{key}={generated[key]}" if key in generated else line)
target.write_text("\n".join(lines) + "\n")
print("Created .env with fresh secrets. Add LLM_API_KEY (free Groq key) to enable the LLM features.")
