#!/bin/sh
# SubagentStop cleanup hook.
#
# Fires after EVERY subagent, but only does work when the deploy-verify agent
# left its PASS marker (.claude/.deploy-verify-pass) -- the agent writes that
# marker only on a healthy deploy. So this is a no-op after any other subagent
# and after a failed deploy. It then removes build/verify leftovers and consumes
# the marker. It must never fail the turn, so every step is best-effort and the
# script always exits 0.
#
# It touches this project only. Docker's build cache is machine-wide and cannot be
# filtered by project, so it is left alone: clearing it would slow every other
# project's builds, and the next verify here. The session scratchpad is left alone
# too, because the session that asked for the verify is still using it.
#
# Configured as a SubagentStop hook in .claude/settings.json.

project_dir="$(git rev-parse --show-toplevel 2>/dev/null)" || exit 0
[ -n "$project_dir" ] || exit 0
marker="$project_dir/.claude/.deploy-verify-pass"

# --- Gate: only clean up after a clean deploy-verify pass ---
[ -f "$marker" ] || exit 0

# --- 1. Python tooling caches (repo-wide; skip venvs, .git, node_modules) ---
find "$project_dir" \
  \( -path '*/.git' -o -path '*/.venv' -o -name node_modules \) -prune -o \
  -type d \( -name __pycache__ -o -name .pytest_cache -o -name .mypy_cache \
             -o -name .ruff_cache \) -print 2>/dev/null \
  | while IFS= read -r d; do rm -rf "$d" 2>/dev/null || true; done

# --- 2. This project's dangling Docker images from the verify build ---
# Only untagged images Compose built for this project (the name pinned in
# docker-compose.yml) -- never named volumes (pgdata/ollama), the tagged images, the
# running stack, or another project's images.
if command -v docker >/dev/null 2>&1; then
  docker image prune -f \
    --filter "label=com.docker.compose.project=rag-assistant-with-real-evals" \
    >/dev/null 2>&1 || true
fi

# --- 3. Stray leftover empty dirs (git can't track these; safe to prune) ---
find "$project_dir" \
  \( -path '*/.git' -o -path '*/.venv' -o -path '*/.claude' -o -name node_modules \) -prune -o \
  -type d -empty -print 2>/dev/null \
  | while IFS= read -r d; do rmdir "$d" 2>/dev/null || true; done

# --- Consume the marker so the next subagent doesn't re-trigger cleanup ---
rm -f "$marker" 2>/dev/null || true

exit 0
