#!/usr/bin/env bash
#
# run.sh - Production deployment script for btcedu
#
# This script safely updates the bitcoin-education application by:
# 1. Pulling latest code from git
# 2. Installing/updating Python dependencies
# 3. Running database migrations
# 4. Restarting the web service
#
# Usage: ./run.sh
#
# Requirements:
# - Must be run from the project root directory
# - Python virtual environment must exist at .venv/
# - User must have sudo privileges for systemctl commands

set -euo pipefail  # Exit on error, undefined variables, and pipe failures

# Configuration
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="${SCRIPT_DIR}"
VENV_PATH="${PROJECT_ROOT}/.venv"
SERVICE_NAME="btcedu-web"
LOG_PREFIX="[run.sh]"

# Colors for output (optional, falls back gracefully if not supported)
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

# Logging functions
log_info() {
    echo -e "${GREEN}${LOG_PREFIX}${NC} $*"
}

log_warn() {
    echo -e "${YELLOW}${LOG_PREFIX}${NC} $*"
}

log_error() {
    echo -e "${RED}${LOG_PREFIX}${NC} $*" >&2
}

# Error handler
error_exit() {
    log_error "FAILED: $1"
    exit 1
}

# Check if initial setup is needed and run deploy/setup-web.sh
check_initial_setup() {
    local needs_setup=false

    # No venv, no .env, or no systemd service → initial setup needed
    if [ ! -d "${VENV_PATH}" ]; then
        needs_setup=true
    elif [ ! -f "${PROJECT_ROOT}/.env" ]; then
        needs_setup=true
    elif ! systemctl cat "${SERVICE_NAME}.service" > /dev/null 2>&1; then
        needs_setup=true
    fi

    if [ "${needs_setup}" = true ]; then
        log_warn "Initial setup incomplete — running deploy/setup-web.sh first..."
        if [ -f "${PROJECT_ROOT}/deploy/setup-web.sh" ]; then
            bash "${PROJECT_ROOT}/deploy/setup-web.sh"
            log_info "Initial setup completed. Continuing with update..."
        else
            error_exit "deploy/setup-web.sh not found. Cannot run initial setup."
        fi
    fi
}

# Check prerequisites
check_prerequisites() {
    log_info "Checking prerequisites..."

    # Check if we're in a git repository
    if ! git rev-parse --git-dir > /dev/null 2>&1; then
        error_exit "Not a git repository. Please run this script from the project root."
    fi

    # Check if virtual environment exists
    if [ ! -d "${VENV_PATH}" ]; then
        error_exit "Virtual environment not found at ${VENV_PATH}. Please create it first with: python -m venv .venv"
    fi

    # Check if Python is available in venv
    if [ ! -f "${VENV_PATH}/bin/python" ]; then
        error_exit "Python not found in virtual environment."
    fi

    # Check for ffmpeg (required for renderer stage)
    if ! command -v ffmpeg > /dev/null 2>&1; then
        log_warn "ffmpeg not found. Video rendering will not work. Install with: sudo apt install ffmpeg"
    fi

    # Check if .env exists (required by systemd EnvironmentFile)
    if [ ! -f "${PROJECT_ROOT}/.env" ]; then
        log_warn ".env not found. Systemd services require EnvironmentFile=${PROJECT_ROOT}/.env"
    fi

    # Check if btcedu is installed
    if ! "${VENV_PATH}/bin/python" -c "import btcedu" 2>/dev/null; then
        log_warn "btcedu package not installed in venv. Will install dependencies."
    fi

    log_info "Prerequisites check passed."
}

# Pull latest code from git
pull_latest_code() {
    log_info "Pulling latest code from git..."

    # Get current branch
    CURRENT_BRANCH=$(git rev-parse --abbrev-ref HEAD)
    log_info "Current branch: ${CURRENT_BRANCH}"

    # Uncommitted changes are unfinished work, and a deployment is not the place
    # to decide what happens to it. Stashing looks harmless but hides the work in
    # a place nobody looks at again -- three such stashes went unnoticed for weeks
    # and one was written by an agent that called this script on its own.
    if ! git diff-index --quiet HEAD -- 2>/dev/null; then
        if [ "${ALLOW_DIRTY:-0}" = "1" ]; then
            log_warn "Uncommitted changes stashed on request (ALLOW_DIRTY=1):"
            git --no-pager diff --stat HEAD -- | sed 's/^/    /'
            git stash push -m "Auto-stash by run.sh at $(date)"
            log_warn "Recover them with: git stash pop"
        else
            git --no-pager diff --stat HEAD -- | sed 's/^/    /' >&2
            error_exit "$(cat <<'MSG'
Uncommitted changes in the working tree (listed above).
Commit them, or discard them with 'git checkout -- <file>', then deploy again.
To stash them anyway, run: ALLOW_DIRTY=1 ./run.sh
MSG
)"
        fi
    fi

    # Pull latest changes
    if ! git pull origin "${CURRENT_BRANCH}"; then
        error_exit "Failed to pull latest code from git."
    fi

    # Show latest commit
    LATEST_COMMIT=$(git log -1 --oneline)
    log_info "Updated to: ${LATEST_COMMIT}"
}

# Install/update dependencies
install_dependencies() {
    log_info "Installing/updating Python dependencies..."

    # Activate virtual environment and install core + web
    if ! "${VENV_PATH}/bin/pip" install -e ".[web,speechcheck]" --quiet; then
        error_exit "Failed to install dependencies."
    fi

    # Install YouTube publishing deps if client_secret.json exists
    if [ -f "data/client_secret.json" ]; then
        log_info "YouTube client secrets found, installing YouTube dependencies..."
        if ! "${VENV_PATH}/bin/pip" install -e ".[youtube]" --quiet 2>/dev/null; then
            log_warn "Failed to install YouTube dependencies. Publishing will not work."
        fi
    fi

    log_info "Dependencies installed successfully."
}

# Run database migrations
run_migrations() {
    log_info "Running database migrations..."

    # Ensure tables exist (idempotent)
    if ! "${VENV_PATH}/bin/btcedu" init-db > /dev/null 2>&1; then
        log_warn "init-db encountered an issue. Proceeding with migrations."
    fi

    # Check migration status first
    if ! "${VENV_PATH}/bin/btcedu" migrate-status > /dev/null 2>&1; then
        log_warn "Could not check migration status. Proceeding with migration anyway."
    fi

    # Run migrations
    if ! "${VENV_PATH}/bin/btcedu" migrate; then
        error_exit "Database migration failed."
    fi

    log_info "Database migrations completed successfully."
}

# Restart services and timers
restart_services() {
    log_info "Restarting services..."

    # Reload systemd in case unit files changed
    sudo -n systemctl daemon-reload

    # Restart web service
    if ! systemctl cat "${SERVICE_NAME}.service" > /dev/null 2>&1; then
        log_warn "Service ${SERVICE_NAME} not found. Skipping restart."
        log_warn "To set up services, run: deploy/setup-web.sh"
        return 0
    fi

    if ! sudo -n systemctl restart "${SERVICE_NAME}"; then
        error_exit "Failed to restart ${SERVICE_NAME} service."
    fi

    # Wait a moment for service to start
    sleep 2

    # Check service status
    if systemctl is-active "${SERVICE_NAME}" > /dev/null; then
        log_info "Service ${SERVICE_NAME} restarted successfully and is running."

        # Health check via API
        if command -v curl > /dev/null 2>&1; then
            sleep 1
            if curl -sf http://localhost:8091/api/health > /dev/null 2>&1; then
                log_info "Health check passed (/api/health)."
            else
                log_warn "Health check failed or endpoint not reachable yet. Service may need more time to start."
            fi
        fi
    else
        log_error "Service ${SERVICE_NAME} failed to start. Check logs with: sudo journalctl -u ${SERVICE_NAME} -n 50"
        exit 1
    fi

    # Restart pipeline timers (if installed)
    for timer in btcedu-detect.timer btcedu-run.timer; do
        if systemctl cat "${timer}" > /dev/null 2>&1; then
            sudo -n systemctl restart "${timer}"
            log_info "Restarted ${timer}."
        fi
    done
}

# Refuse to deploy while the evening broadcast is produced (19:30-23:30).
# Restarting the services then interrupts recording, pipeline or publishing of
# the running episode. Now that the coordinator may deploy on its own, this is
# enforced here instead of relying on everyone remembering the rule.
check_broadcast_window() {
    local now="${1:-$(date +%H%M)}"
    if ! [[ "${now}" =~ ^[0-9]{4}$ ]]; then
        error_exit "Cannot read the current time (${now}); refusing to deploy."
    fi
    # Strip a leading zero so 0930 is not read as octal.
    local minutes
    minutes=$((10#${now}))
    if [ "${minutes}" -ge 1930 ] && [ "${minutes}" -le 2330 ]; then
        if [ "${ALLOW_BROADCAST_WINDOW:-0}" = "1" ]; then
            log_warn "Deploying inside the broadcast window on request (${now})."
            return
        fi
        error_exit "$(cat <<MSG
Refusing to deploy at ${now}: the evening broadcast runs between 19:30 and 23:30
and restarting the services would interrupt it. Deploy afterwards, or override
with: ALLOW_BROADCAST_WINDOW=1 ./run.sh
MSG
)"
    fi
}

# Only the production checkout may deploy. A linked worktree (the coordinator
# works in ../bitcoin-education-roadmap) has no .venv and no .env, which would
# send check_initial_setup into deploy/setup-web.sh -- installing packages and
# overwriting systemd units instead of updating the running system.
check_production_checkout() {
    if [ -f "${PROJECT_ROOT}/.git" ]; then
        error_exit "$(cat <<MSG
${PROJECT_ROOT} is a linked git worktree, not the production checkout.
Merge the branch into the main checkout and deploy there:
  cd \$(git rev-parse --path-format=absolute --git-common-dir)/.. && ./run.sh
MSG
)"
    fi
}

# The pre-push hook refuses commits without QA approval (.githooks/pre-push).
# Linked as .git/hooks/pre-push, which every worktree shares; a hook someone
# installed by hand is left alone.
install_git_hooks() {
    local hook link="../../.githooks/pre-push"
    hook="$(git rev-parse --git-common-dir)/hooks/pre-push"
    if [ -L "${hook}" ] && [ "$(readlink "${hook}")" = "${link}" ]; then
        return 0
    fi
    if [ -e "${hook}" ] || [ -L "${hook}" ]; then
        log_warn "Existing ${hook} left in place; QA pre-push hook not installed"
        return 0
    fi
    mkdir -p "$(dirname "${hook}")"
    ln -s "${link}" "${hook}"
    log_info "Installed QA pre-push hook"
}

# Main execution
main() {
    log_info "Starting deployment process..."
    log_info "Project root: ${PROJECT_ROOT}"

    # Change to project root
    cd "${PROJECT_ROOT}"

    # A linked worktree must never deploy, and never during the broadcast
    check_production_checkout
    check_broadcast_window

    # Run initial setup if needed (venv, .env, systemd missing)
    check_initial_setup

    # Execute deployment steps
    check_prerequisites
    pull_latest_code
    install_git_hooks
    install_dependencies
    run_migrations
    restart_services

    log_info "=========================================="
    log_info "Deployment completed successfully!"
    log_info "=========================================="
    log_info "Check service status: sudo systemctl status ${SERVICE_NAME}"
    log_info "View logs: sudo journalctl -u ${SERVICE_NAME} -f"
}

# Run main function. Sourcing the script (the tests do) only defines it, so the
# guards can be exercised without ever starting a deployment.
if [ "${BASH_SOURCE[0]}" = "${0}" ]; then
    main "$@"
fi
