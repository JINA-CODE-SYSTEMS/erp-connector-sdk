#!/bin/sh
# Point this clone's git hooks at hooks/, so pre-push runs.
set -e
cd "$(git rev-parse --show-toplevel)"
chmod +x hooks/pre-push
git config core.hooksPath hooks
echo "hooks installed: pre-push runs lint, the import contract and the tests"
