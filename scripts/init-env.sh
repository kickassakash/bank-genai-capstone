#!/usr/bin/env bash
# Create .env from .env.example (if missing) and fill local-only secrets with random values.
# Azure values (endpoint, key, connection string, deployment names) must still be filled in by hand.
set -euo pipefail
cd "$(dirname "$0")/.."
[ -f .env ] || { cp .env.example .env; echo "created .env from .env.example"; }

rand() { python3 -c "import secrets; print(secrets.token_urlsafe(${1:-32}))"; }
for var in JWT_SECRET INTERNAL_SERVICE_TOKEN POSTGRES_PASSWORD RABBITMQ_PASSWORD ADMIN_PASSWORD; do
  if ! grep -q "^${var}=" .env; then
    echo "${var}=$(rand)" >> .env; echo "added ${var}"
  elif grep -q "^${var}=<" .env; then
    sed -i "s#^${var}=<.*#${var}=$(rand)#" .env; echo "generated ${var}"
  fi
done
chmod 600 .env
missing=$(grep -E '^[A-Z_]+=<' .env | cut -d= -f1 || true)
if [ -n "$missing" ]; then
  echo "Still to fill in .env:"; echo "$missing" | sed 's/^/  - /'
else
  echo ".env complete"
fi
