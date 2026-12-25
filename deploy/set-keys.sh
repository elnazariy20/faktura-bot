#!/bin/bash
# Вписывает ключи моделей в .env на сервере. Ввод не виден и не попадает в историю команд.
# Запуск: sudo bash deploy/set-keys.sh   (пустой ввод = ключ не менять)
set -euo pipefail
cd "$(dirname "$0")/.."
tmp=$(mktemp .env.XXXXXX)
trap 'rm -f "$tmp"' EXIT
cat .env > "$tmp"
for name in GEMINI_API_KEY ZAI_API_KEY; do
  read -rsp "$name: " value; echo
  value=$(printf '%s' "$value" | tr -d '[:space:]')
  [ -n "$value" ] || continue
  sed -i "/^$name=/d" "$tmp"
  [ -z "$(tail -c1 "$tmp")" ] || echo >> "$tmp"
  printf '%s=%s\n' "$name" "$value" >> "$tmp"
done
chown --reference=.env "$tmp"; chmod --reference=.env "$tmp"
mv "$tmp" .env
systemctl restart faktura-bot && sleep 4 && systemctl is-active faktura-bot
