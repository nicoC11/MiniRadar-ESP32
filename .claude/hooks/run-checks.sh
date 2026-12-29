#!/usr/bin/env bash
# Hook Stop: compila con datos falsos antes de dar el turno por terminado.
command -v jq >/dev/null || exit 0
INPUT=$(cat)

# Evita bucles: si ya es un reintento provocado por este hook, deja parar
if [ "$(printf '%s' "$INPUT" | jq -r '.stop_hook_active // false')" = "true" ]; then
  exit 0
fi

cd "$CLAUDE_PROJECT_DIR" || exit 0

block() {
  printf 'La compilacion falla. Corrigelo antes de terminar:\n%s\n' "$(printf '%s' "$1" | tail -n 40)" \
    | jq -Rs '{decision: "block", reason: .}'
  exit 0
}

PIO=$(command -v pio || echo "$HOME/.platformio/penv/bin/pio")
[ -x "$PIO" ] || exit 0

# Compila si hay cambios sin commitear en el firmware, o si git no responde
if ! git rev-parse --is-inside-work-tree >/dev/null 2>&1 \
   || [ -n "$(git status --porcelain -- src include platformio.ini secrets_dummy 2>/dev/null)" ]; then
  OUTPUT=$("$PIO" run -e check 2>&1) || block "$OUTPUT"
fi
exit 0