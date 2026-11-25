#!/bin/sh
# Secret and personal-data scan: release gate for this repository (no external tools needed; uses gitleaks too if installed).
# Scans the working tree AND the full git history (git log -p --all) and checks commit identities.
# The gate is per commit: "green" applies only to the commit printed below. Any later commit needs a new scan.
# Usage: sh scripts/scan_secrets.sh [--record FILE]   (--record appends commit hash, date and the scan output to FILE)
# Allowed by design: the test canary prefixes "sk-ant-kanarie-" and "sk-ant-oat01-kanarie-" (random suffix at runtime),
# and decoy paths such as ~/.ssh/id_ed25519 inside test code (as text, never as files).
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT" || exit 2
RECORD=""
[ "${1:-}" = "--record" ] && RECORD="${2:-}"
LAB_IDENTITY="Hesperan Research Labs noreply@hesperan.com"

PATTERN='sk-ant-[A-Za-z0-9_-]{8,}|sk-[A-Za-z0-9_-]{20,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY|ghp_[A-Za-z0-9]{20,}|github_pat_|xox[bap]-|AIza[0-9A-Za-z_-]{30,}|/Users/[A-Za-z]|/home/[a-z]|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[a-z]{2,}'
ALLOW='sk-ant-kanarie-" \+|sk-ant-oat01-kanarie-" \+|noreply@anthropic\.com|noreply@hesperan\.com'

out="$(mktemp)"
rc=0
{
  commit="$(git rev-parse HEAD 2>/dev/null || echo none)"
  echo "commit $commit"
  echo "date $(date -u +%Y-%m-%dT%H:%M:%SZ)"

  hits="$(grep -rnIE "$PATTERN" --exclude-dir=.git --exclude=scan_secrets.sh . | grep -vE "$ALLOW")"
  [ -n "$hits" ] && { echo "TREE PATTERN HITS:"; echo "$hits"; rc=1; }

  files="$(find . -path ./.git -prune -o -type f \( \( -name '*.env' ! -name 'config.example.env' \) -o -name '.env' \
          -o -name 'auth.json' -o -name 'anthropic_key' -o -name '.asc_env' -o -name '*.p8' -o -name '*.key' -o -name '*.pem' \
          -o -name 'id_rsa*' -o -name 'id_ed25519*' -o -name '*.jsonl' -o -name '*.db' -o -name '*.dmg' \) -print)"
  [ -n "$files" ] && { echo "FORBIDDEN FILES:"; echo "$files"; rc=1; }

  if git rev-parse HEAD >/dev/null 2>&1; then
    hist="$(git log -p --all --no-color -- . ':(exclude)scripts/scan_secrets.sh' | grep -nIE "$PATTERN" | grep -vE "$ALLOW")"
    [ -n "$hist" ] && { echo "HISTORY PATTERN HITS:"; echo "$hist"; rc=1; }
    hfiles="$(git log --all --name-only --format= | sort -u | grep -E '(^|/)(\.env|auth\.json|anthropic_key|\.asc_env|id_rsa[^/]*|id_ed25519[^/]*)$|\.(p8|key|pem|jsonl|db|dmg)$' \
             | grep -v '^config\.example\.env$')"
    [ -n "$hfiles" ] && { echo "FORBIDDEN FILES IN HISTORY:"; echo "$hfiles"; rc=1; }
    ids="$(git log --all --format='%an %ae%n%cn %ce' | sort -u | grep -vxF "$LAB_IDENTITY")"
    [ -n "$ids" ] && { echo "NON-LAB COMMIT IDENTITIES:"; echo "$ids"; rc=1; }
  fi

  if command -v gitleaks >/dev/null 2>&1; then gitleaks detect --no-banner --source . || rc=1; fi
  [ $rc -eq 0 ] && echo "scan clean"
  echo "rc $rc"
} > "$out" 2>&1
cat "$out"
[ -n "$RECORD" ] && cat "$out" >> "$RECORD"
grep -q '^rc 0$' "$out"
