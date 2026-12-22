#!/usr/bin/env bash
# ==============================================================================
# ONX Manager — Standard Installer (Linux / macOS)
# ==============================================================================
# Usage (local checkout):
#   ./install.sh [options]
#
# Usage (one-line curl-pipe):
#   curl -fsSL https://raw.githubusercontent.com/mohamed-hisham-swidan/onx-manager/master/install.sh | bash
#
# Options:
#   --mode=vps|local     Deployment profile (vps = full server panel + systemd;
#                        local = streamlined personal desktop + app launcher)
#   --dir=<path>         Installation directory
#   --port=<port>        Backend HTTP port (1024..65535, default: 8000)
#   --host=<bind_host>   Bind address (default: 0.0.0.0 for vps, 127.0.0.1 for local)
#   --yes, -y            Accept defaults without interactive prompts
#   --verbose            Show full installer command output
#   --rebuild-ui         Rebuild frontend/dist even if it already exists
#   --install-docker     Install Docker automatically when it is missing
#   --dry-run            Validate arguments and print planned actions without modifying system
#   --uninstall          Remove ONX Manager service, CLI wrapper, and desktop launcher
#   --help, -h           Show this help message
# ==============================================================================

set -euo pipefail

ONX_REPO_URL="${ONX_REPO_URL:-https://github.com/mohamed-hisham-swidan/onx-manager.git}"
ONX_REPO_BRANCH="${ONX_REPO_BRANCH:-master}"
if [ "$ONX_REPO_BRANCH" = "master" ]; then
    ONX_REPO_TARBALL_URL="${ONX_REPO_TARBALL_URL:-https://github.com/mohamed-hisham-swidan/onx-manager/archive/refs/heads/master.tar.gz}"
else
    ONX_REPO_TARBALL_URL="${ONX_REPO_TARBALL_URL:-https://github.com/mohamed-hisham-swidan/onx-manager/archive/refs/heads/${ONX_REPO_BRANCH}.tar.gz}"
fi
PYTHON_EXACT_PROBE='import sys; sys.exit(0 if sys.version_info[:2] == (3, 12) else 1)'

MODE=""
INSTALL_DIR=""
PORT="8000"
BIND_HOST=""
AUTO_YES=0
VERBOSE=0
REBUILD_UI=0
INSTALL_DOCKER=0
DRY_RUN=0
UNINSTALL=0
DOCKER_STATUS="unknown"
DOCKER_ADDED_TO_GROUP=0

IS_TTY=0
if [ -t 1 ] && [ -z "${CI:-}" ]; then
    IS_TTY=1
fi
TOTAL_STEPS=7
CURRENT_STEP=1
CURRENT_PCT=0

BOLD=""
DIM=""
GREEN=""
YELLOW=""
RED=""
CYAN=""
RESET=""
if [ "$IS_TTY" -eq 1 ]; then
    BOLD=$'\033[1m'
    DIM=$'\033[2m'
    GREEN=$'\033[32m'
    YELLOW=$'\033[33m'
    RED=$'\033[31m'
    CYAN=$'\033[36m'
    RESET=$'\033[0m'
fi

set_stage() {
    CURRENT_STEP="$1"
    CURRENT_PCT="$2"
}

clear_progress_line() {
    if [ "$IS_TTY" -eq 1 ]; then
        printf "\r\033[2K"
    fi
}

log_info()  { clear_progress_line; printf "  %s▸%s %s\n" "${CYAN}" "${RESET}" "$1"; }
log_ok()    { clear_progress_line; printf "  %s✓%s %s\n" "${GREEN}" "${RESET}" "$1"; }
log_warn()  { clear_progress_line; printf "  %s⚠%s %s\n" "${YELLOW}" "${RESET}" "$1" >&2; }
log_err()   { clear_progress_line; printf "  %s✖%s %s\n" "${RED}" "${RESET}" "$1" >&2; }

print_help() {
    cat <<'EOF'
ONX Manager Installer (v0.1.1)

Usage:
  ./install.sh [options]
  curl -fsSL https://raw.githubusercontent.com/mohamed-hisham-swidan/onx-manager/master/install.sh | bash

Options:
  --mode=vps|local     Deployment profile:
                         vps   Full server panel, systemd service, onx CLI
                         local Personal machine panel, ~/.local/bin/onx, desktop icon
  --dir=<path>         Installation directory
  --port=<port>        HTTP port (1024..65535, default: 8000)
  --host=<bind_host>   Bind IP (default: 0.0.0.0 for vps, 127.0.0.1 for local)
  --yes, -y            Non-interactive mode (accept defaults)
  --verbose            Stream full uv/npm/alembic output
  --rebuild-ui         Rebuild frontend/dist even if it already exists
  --install-docker     Install Docker automatically when it is missing
  --dry-run            Validate arguments and print planned steps without making changes
  --uninstall          Stop service and remove onx CLI / desktop entry (preserves data)
  --help, -h           Show this help message
EOF
}

parse_port() {
    local val="$1"
    if [[ ! "$val" =~ ^[0-9]+$ ]] || [ "$val" -lt 1024 ] || [ "$val" -gt 65535 ]; then
        log_err "Invalid port '$val' (must be an integer between 1024 and 65535)."
        exit 1
    fi
}

while [ $# -gt 0 ]; do
    case "$1" in
        --mode=*)
            MODE="${1#*=}"
            ;;
        --mode)
            shift
            [ $# -gt 0 ] || { log_err "--mode requires a value (vps|local)"; exit 1; }
            MODE="$1"
            ;;
        --dir=*)
            INSTALL_DIR="${1#*=}"
            ;;
        --dir)
            shift
            [ $# -gt 0 ] || { log_err "--dir requires a path"; exit 1; }
            INSTALL_DIR="$1"
            ;;
        --port=*)
            PORT="${1#*=}"
            ;;
        --port)
            shift
            [ $# -gt 0 ] || { log_err "--port requires a port number"; exit 1; }
            PORT="$1"
            ;;
        --host=*)
            BIND_HOST="${1#*=}"
            ;;
        --host)
            shift
            [ $# -gt 0 ] || { log_err "--host requires a bind address"; exit 1; }
            BIND_HOST="$1"
            ;;
        --yes|-y)
            AUTO_YES=1
            ;;
        --verbose)
            VERBOSE=1
            ;;
        --rebuild-ui)
            REBUILD_UI=1
            ;;
        --install-docker)
            INSTALL_DOCKER=1
            ;;
        --dry-run)
            DRY_RUN=1
            ;;
        --uninstall)
            UNINSTALL=1
            ;;
        --help|-h)
            print_help
            exit 0
            ;;
        *)
            log_err "Unknown option: $1 (use --help for usage)"
            exit 1
            ;;
    esac
    shift
done

parse_port "$PORT"

if [ -n "$MODE" ] && [ "$MODE" != "vps" ] && [ "$MODE" != "local" ]; then
    log_err "Invalid mode '$MODE'. Choose 'vps' or 'local'."
    exit 1
fi

prompt_read() {
    local prompt_text="$1"
    local default_val="$2"
    local reply=""
    if [ "$AUTO_YES" -eq 1 ]; then
        printf "%s" "$default_val"
        return 0
    fi
    if [ -t 0 ]; then
        read -r -p "$prompt_text" reply || true
    elif [ -r /dev/tty ]; then
        read -r -p "$prompt_text" reply </dev/tty || true
    else
        printf "%s" "$default_val"
        return 0
    fi
    printf "%s" "${reply:-$default_val}"
}

detect_local_repo_root() {
    local src="${BASH_SOURCE[0]:-}"
    if [ -n "$src" ] && [ "$src" != "bash" ] && [ "$src" != "-" ] && [ -f "$src" ]; then
        local dir
        dir="$(cd "$(dirname "$src")" && pwd)"
        if [ -f "${dir}/backend/pyproject.toml" ] && [ -f "${dir}/frontend/package.json" ]; then
            printf "%s" "$dir"
            return 0
        fi
    fi
    local cwd
    cwd="$(pwd)"
    if [ -f "${cwd}/backend/pyproject.toml" ] && [ -f "${cwd}/frontend/package.json" ]; then
        printf "%s" "$cwd"
        return 0
    fi
    return 1
}

run_step() {
    local label="$1"
    shift
    local prefix="[${CURRENT_STEP}/${TOTAL_STEPS}]"
    if [ "$VERBOSE" -eq 1 ]; then
        log_info "${prefix} (${CURRENT_PCT}%) ${label}..."
        "$@"
        log_ok "${prefix} ${label} (${CURRENT_PCT}%)"
        return 0
    fi
    local tmp_log
    tmp_log="$(mktemp)"
    if [ "$IS_TTY" -eq 1 ]; then
        local frames=('⠋' '⠙' '⠹' '⠸' '⠼' '⠴' '⠦' '⠧' '⠇' '⠏')
        local idx=0
        local start_ts
        start_ts="$(date +%s)"
        "$@" >"$tmp_log" 2>&1 &
        local pid=$!
        while kill -0 "$pid" 2>/dev/null; do
            local now_ts elapsed frame
            now_ts="$(date +%s)"
            elapsed=$((now_ts - start_ts))
            frame="${frames[$((idx % ${#frames[@]}))]}"
            printf "\r\033[2K  %s%s%s %s %s (%s%% · %ss)" \
                "${CYAN}" "$frame" "${RESET}" "$prefix" "$label" "$CURRENT_PCT" "$elapsed"
            idx=$((idx + 1))
            sleep 0.15
        done
        local rc=0
        wait "$pid" || rc=$?
        if [ "$rc" -eq 0 ]; then
            printf "\r\033[2K  %s✓%s %s %s (%s%%)\n" \
                "${GREEN}" "${RESET}" "$prefix" "$label" "$CURRENT_PCT"
            rm -f "$tmp_log"
            return 0
        else
            printf "\r\033[2K  %s✖%s %s %s (%s%%)\n" \
                "${RED}" "${RESET}" "$prefix" "$label" "$CURRENT_PCT" >&2
            tail -n 40 "$tmp_log" >&2 || true
            printf "  %sFull step log:%s %s\n" "${DIM}" "${RESET}" "$tmp_log" >&2
            return "$rc"
        fi
    else
        printf "  %s (%s%%) %s...\n" "$prefix" "$CURRENT_PCT" "$label"
        if "$@" >"$tmp_log" 2>&1; then
            printf "  [OK] %s %s (%s%%)\n" "$prefix" "$label" "$CURRENT_PCT"
            rm -f "$tmp_log"
            return 0
        else
            local rc=$?
            printf "  [ERR] %s %s (%s%%)\n" "$prefix" "$label" "$CURRENT_PCT" >&2
            tail -n 40 "$tmp_log" >&2 || true
            printf "  Full step log: %s\n" "$tmp_log" >&2
            return "$rc"
        fi
    fi
}

run_as_root_cmd() {
    if [ "$(id -u)" -eq 0 ]; then
        "$@"
    elif command -v sudo >/dev/null 2>&1; then
        sudo "$@"
    else
        return 1
    fi
}

download_file() {
    local url="$1"
    local dest="$2"
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL "$url" -o "$dest"
    elif command -v wget >/dev/null 2>&1; then
        wget -qO "$dest" "$url"
    else
        return 1
    fi
}

if [ "$UNINSTALL" -eq 1 ]; then
    echo ""
    printf "  %sONX Manager — Uninstaller%s\n" "${BOLD}" "${RESET}"
    echo ""
    if [ "$DRY_RUN" -eq 1 ]; then
        echo "  [DRY RUN] Would stop/disable onx-manager.service (system or user) if present"
        echo "  [DRY RUN] Would remove /usr/local/bin/onx and ~/.local/bin/onx"
        echo "  [DRY RUN] Would remove ~/.local/share/applications/onx-manager.desktop and icon"
        echo "  [DRY RUN] Would preserve data/servers/config directories"
        exit 0
    fi

    if command -v systemctl >/dev/null 2>&1; then
        if [ -f /etc/systemd/system/onx-manager.service ]; then
            run_as_root_cmd systemctl disable --now onx-manager.service >/dev/null 2>&1 || true
            run_as_root_cmd rm -f /etc/systemd/system/onx-manager.service || true
            run_as_root_cmd systemctl daemon-reload >/dev/null 2>&1 || true
            log_ok "Removed system systemd service onx-manager.service"
        fi
        if [ -f "${HOME}/.config/systemd/user/onx-manager.service" ]; then
            systemctl --user disable --now onx-manager.service >/dev/null 2>&1 || true
            rm -f "${HOME}/.config/systemd/user/onx-manager.service"
            systemctl --user daemon-reload >/dev/null 2>&1 || true
            log_ok "Removed user systemd service onx-manager.service"
        fi
    fi

    for bin_path in "/usr/local/bin/onx" "${HOME}/.local/bin/onx"; do
        if [ -f "$bin_path" ] || [ -L "$bin_path" ]; then
            if [ -w "$(dirname "$bin_path")" ]; then
                rm -f "$bin_path"
            else
                run_as_root_cmd rm -f "$bin_path" || true
            fi
            log_ok "Removed CLI wrapper: $bin_path"
        fi
    done

    rm -f "${HOME}/.local/share/applications/onx-manager.desktop"
    rm -f "${HOME}/.local/share/icons/hicolor/scalable/apps/onx-manager.svg"
    log_ok "Removed desktop launcher entry (if present)"
    log_info "User data, worlds, backups, and config keys were preserved."
    exit 0
fi

echo ""
printf "  %sONX Manager Installer (v0.1.1)%s\n" "${BOLD}" "${RESET}"
printf "  %sSelf-hosted Minecraft Server Panel & GitOps Engine%s\n" "${DIM}" "${RESET}"
echo ""

if [ -z "$MODE" ]; then
    if [ "$AUTO_YES" -eq 1 ] || { [ ! -t 0 ] && [ ! -r /dev/tty ]; }; then
        MODE="vps"
    else
        echo "  Choose deployment profile:"
        echo "    1) VPS / Server Mode  — Full panel, systemd service, onx CLI"
        echo "    2) Local / Desktop    — Streamlined personal UI, ~/.local/bin/onx, app icon"
        echo ""
        choice="$(prompt_read "  Select [1/2] (default: 1): " "1")"
        case "$choice" in
            2|local|LOCAL) MODE="local" ;;
            *) MODE="vps" ;;
        esac
    fi
fi

LOCAL_REPO=""
if LOCAL_REPO="$(detect_local_repo_root 2>/dev/null || true)" && [ -n "$LOCAL_REPO" ]; then
    :
else
    LOCAL_REPO=""
fi

if [ -z "$INSTALL_DIR" ]; then
    if [ "$MODE" = "local" ]; then
        if [ -n "$LOCAL_REPO" ]; then
            INSTALL_DIR="$LOCAL_REPO"
        else
            INSTALL_DIR="${HOME}/.local/share/onx-manager"
        fi
    else
        if [ -n "$LOCAL_REPO" ]; then
            INSTALL_DIR="$LOCAL_REPO"
        elif [ "$(id -u)" -eq 0 ] || command -v sudo >/dev/null 2>&1; then
            INSTALL_DIR="/opt/onx-manager"
        else
            INSTALL_DIR="${HOME}/.local/share/onx-manager"
        fi
    fi
fi

if [ -z "$BIND_HOST" ]; then
    if [ "$MODE" = "local" ]; then
        BIND_HOST="127.0.0.1"
    else
        BIND_HOST="0.0.0.0"
    fi
fi

if [ "$DRY_RUN" -eq 1 ]; then
    echo "  [DRY RUN] Installer Plan"
    echo "    ONX_DEPLOYMENT_PROFILE=${MODE}"
    echo "    INSTALL_DIR=${INSTALL_DIR}"
    echo "    ONX_PANEL_BIND_HOST=${BIND_HOST}"
    echo "    ONX_PANEL_BIND_PORT=${PORT}"
    echo "    PYTHON_PIN=3.12 (exact via uv)"
    echo "    NODE_PIN=22 LTS (portable, auto-provisioned when npm is missing)"
    echo "    CLOUDFLARED=portable (auto-provisioned into .runtime/bin when missing)"
    if [ "$MODE" = "vps" ]; then
        echo "    SERVICE=systemd (onx-manager.service)"
        echo "    CLI=onx (start|stop|restart|status|logs|update|open)"
    else
        echo "    DESKTOP_ENTRY=~/.local/share/applications/onx-manager.desktop"
        echo "    CLI=~/.local/bin/onx (start|stop|restart|status|logs|open|update)"
    fi
    exit 0
fi

set_stage 1 10
# 1. Preflight Docker availability, auto-start, and optional auto-install
docker_engine_ready() {
    command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1
}

docker_permission_denied() {
    command -v docker >/dev/null 2>&1 || return 1
    local err_out=""
    err_out="$(docker info 2>&1 >/dev/null || true)"
    case "$err_out" in
        *"permission denied"*|*"Got permission denied"*|*"Permission denied"*)
            return 0
            ;;
    esac
    return 1
}

wait_for_docker() {
    local timeout_seconds="${1:-45}"
    local waited=0
    while [ "$waited" -lt "$timeout_seconds" ]; do
        if docker_engine_ready; then
            return 0
        fi
        sleep 3
        waited=$((waited + 3))
    done
    return 1
}

docker_should_install() {
    [ "$INSTALL_DOCKER" -eq 1 ] && return 0
    local reply=""
    if [ -t 0 ]; then
        read -r -p "  Docker is required to run Minecraft servers. Install Docker now? [Y/n]: " reply || true
    elif [ -r /dev/tty ]; then
        read -r -p "  Docker is required to run Minecraft servers. Install Docker now? [Y/n]: " reply </dev/tty || true
    else
        return 1
    fi
    case "$reply" in
        ""|y|Y|yes|YES) return 0 ;;
        *) return 1 ;;
    esac
}

start_docker_linux() {
    if command -v systemctl >/dev/null 2>&1; then
        if [ "$(id -u)" -eq 0 ]; then
            systemctl start docker >/dev/null 2>&1 || true
            return 0
        elif sudo -n true >/dev/null 2>&1; then
            sudo systemctl start docker >/dev/null 2>&1 || true
            return 0
        fi
    fi
    log_warn "Could not start Docker automatically."
    log_warn "Run: sudo systemctl start docker"
    log_warn "Then grant socket access: sudo usermod -aG docker ${USER:-$(id -un)}"
    return 1
}

install_docker_linux() {
    DOCKER_ADDED_TO_GROUP=0
    if ! command -v curl >/dev/null 2>&1; then
        log_warn "curl is required to install Docker automatically."
        return 1
    fi
    log_info "Installing Docker Engine via get.docker.com..."
    if [ "$(id -u)" -eq 0 ]; then
        if ! curl -fsSL https://get.docker.com | sh; then
            return 1
        fi
    elif command -v sudo >/dev/null 2>&1; then
        if ! curl -fsSL https://get.docker.com | sudo sh; then
            return 1
        fi
        if sudo usermod -aG docker "${USER:-$(id -un)}"; then
            DOCKER_ADDED_TO_GROUP=1
        fi
    else
        log_warn "Neither root nor sudo is available to install Docker automatically."
        return 1
    fi
    if command -v systemctl >/dev/null 2>&1; then
        run_as_root_cmd systemctl enable --now docker >/dev/null 2>&1 || true
    fi
    return 0
}

install_docker_darwin() {
    if command -v brew >/dev/null 2>&1; then
        log_info "Installing Docker Desktop via Homebrew..."
        brew install --cask docker
        return 0
    fi
    log_warn "Homebrew is not installed. Install Docker Desktop for Mac from:"
    log_warn "  https://docs.docker.com/desktop/install/mac-install/"
    return 1
}

check_docker_preflight() {
    local os_name
    os_name="$(uname -s)"

    if docker_engine_ready; then
        DOCKER_STATUS="running"
        log_ok "Docker engine is running"
        return 0
    fi

    if command -v docker >/dev/null 2>&1 || { [ "$os_name" = "Darwin" ] && [ -d "/Applications/Docker.app" ]; }; then
        if [ "$os_name" != "Darwin" ] && docker_permission_denied; then
            DOCKER_STATUS="needs_relogin"
            log_warn "Docker is installed, but the current user lacks permission to access /var/run/docker.sock."
            log_warn "Grant access with: sudo usermod -aG docker ${USER:-$(id -un)}"
            log_warn "Then log out and back in (or run: newgrp docker) before creating Minecraft servers."
            return 0
        fi
        if [ "$os_name" = "Darwin" ]; then
            if docker_permission_denied; then
                DOCKER_STATUS="permission_denied"
                log_warn "Docker is installed, but the current user lacks permission to access the Docker socket."
                log_warn "Verify Docker Desktop / socket permissions before creating Minecraft servers."
                return 0
            fi
            if [ -d "/Applications/Docker.app" ]; then
                log_info "Starting Docker Desktop..."
                open -a Docker >/dev/null 2>&1 || true
            fi
            if wait_for_docker 45; then
                DOCKER_STATUS="running"
                log_ok "Docker engine is running"
            else
                DOCKER_STATUS="not_running"
                log_warn "Docker Desktop did not become ready within 45 seconds."
                log_warn "Open Docker Desktop manually before creating Minecraft servers."
            fi
        else
            log_info "Starting the Docker daemon..."
            if start_docker_linux; then
                if docker_permission_denied; then
                    DOCKER_STATUS="needs_relogin"
                    log_warn "Docker daemon is running, but this shell lacks permission for /var/run/docker.sock."
                    log_warn "Log out and back in (or run: newgrp docker) before creating Minecraft servers."
                elif wait_for_docker 45; then
                    DOCKER_STATUS="running"
                    log_ok "Docker engine is running"
                elif docker_permission_denied; then
                    DOCKER_STATUS="needs_relogin"
                    log_warn "Docker daemon is running, but this shell lacks permission for /var/run/docker.sock."
                    log_warn "Log out and back in (or run: newgrp docker) before creating Minecraft servers."
                else
                    DOCKER_STATUS="not_running"
                    log_warn "Docker daemon did not become ready within 45 seconds."
                    log_warn "Verify Docker health with: sudo systemctl status docker"
                fi
            else
                DOCKER_STATUS="not_running"
            fi
        fi
        return 0
    fi

    if docker_should_install; then
        local installed=1
        if [ "$os_name" = "Darwin" ]; then
            install_docker_darwin || installed=0
        else
            install_docker_linux || installed=0
        fi
        if [ "$installed" -eq 1 ]; then
            if [ "$os_name" != "Darwin" ] && { [ "$DOCKER_ADDED_TO_GROUP" -eq 1 ] || docker_permission_denied; }; then
                DOCKER_STATUS="needs_relogin"
                log_warn "Docker was installed and ${USER:-$(id -un)} was added to the 'docker' group."
                log_warn "Log out and back in (or run: newgrp docker) for docker group access to take effect."
            elif wait_for_docker 45; then
                DOCKER_STATUS="running"
                log_ok "Docker engine is running"
            else
                DOCKER_STATUS="not_running"
                log_warn "Docker was installed but is not running yet."
                if [ "$os_name" = "Darwin" ]; then
                    log_warn "Open Docker Desktop before creating Minecraft servers."
                else
                    log_warn "Log out and back in (for docker group access), then start Docker."
                fi
            fi
        else
            DOCKER_STATUS="missing"
        fi
        return 0
    fi

    DOCKER_STATUS="missing"
    log_warn "Docker is required to run Minecraft servers, but it is not installed."
    if [ "$os_name" = "Darwin" ]; then
        log_warn "Re-run with --install-docker, or run: brew install --cask docker"
    else
        log_warn "Re-run with --install-docker, or run: curl -fsSL https://get.docker.com | sh"
        log_warn "Then grant socket access: sudo usermod -aG docker ${USER:-$(id -un)}"
    fi
    return 0
}

check_docker_preflight

if ! command -v git >/dev/null 2>&1; then
    log_info "Note: git is not installed. Simple Mode works normally; install git only if you plan to enable Git & Versioning (Advanced Mode)."
fi

# 2. Ensure repository files exist in INSTALL_DIR
set_stage 2 22
if [ -f "${INSTALL_DIR}/.onx-update/active.json" ]; then
    log_err "This installation is managed by onx update; do not reinstall over it."
    exit 1
fi
if [ ! -f "${INSTALL_DIR}/backend/pyproject.toml" ]; then
    if [ ! -w "$(dirname "$INSTALL_DIR")" ] && [ "$(id -u)" -ne 0 ]; then
        run_as_root_cmd mkdir -p "$INSTALL_DIR"
        run_as_root_cmd chown "$(id -u):$(id -g)" "$INSTALL_DIR"
    else
        mkdir -p "$INSTALL_DIR"
    fi
    if command -v git >/dev/null 2>&1; then
        run_step "Cloning ONX Manager (${ONX_REPO_BRANCH}) into ${INSTALL_DIR}" \
            git clone --depth 1 --branch "$ONX_REPO_BRANCH" "$ONX_REPO_URL" "$INSTALL_DIR"
    else
        if ! command -v tar >/dev/null 2>&1; then
            log_err "Neither git nor tar is available to download ONX Manager into ${INSTALL_DIR}."
            exit 1
        fi
        tmp_tar="$(mktemp)"
        log_info "git not found; downloading ONX Manager archive (${ONX_REPO_BRANCH})..."
        if ! download_file "$ONX_REPO_TARBALL_URL" "$tmp_tar"; then
            rm -f "$tmp_tar"
            log_err "Failed to download ONX Manager archive from ${ONX_REPO_TARBALL_URL}."
            exit 1
        fi
        if ! run_step "Extracting ONX Manager archive into ${INSTALL_DIR}" \
            tar -xzf "$tmp_tar" -C "$INSTALL_DIR" --strip-components=1; then
            rm -f "$tmp_tar"
            exit 1
        fi
        rm -f "$tmp_tar"
    fi
else
    log_ok "Using existing workspace at ${INSTALL_DIR}"
fi

INSTALL_DIR="$(cd "$INSTALL_DIR" && pwd)"
BACKEND_DIR="${INSTALL_DIR}/backend"
FRONTEND_DIR="${INSTALL_DIR}/frontend"
VENV_DIR="${BACKEND_DIR}/.venv"
VENV_PY="${VENV_DIR}/bin/python"

# 2. Ensure uv is installed and provision isolated Python 3.12
set_stage 3 48
export PATH="${HOME}/.local/bin:${HOME}/.cargo/bin:${PATH}"
if ! command -v uv >/dev/null 2>&1; then
    if command -v curl >/dev/null 2>&1; then
        run_step "Installing uv package manager" bash -c "curl -LsSf https://astral.sh/uv/install.sh | sh"
        export PATH="${HOME}/.local/bin:${HOME}/.cargo/bin:${PATH}"
    fi
fi

if command -v uv >/dev/null 2>&1; then
    run_step "Provisioning isolated Python 3.12 via uv" uv python install 3.12
    if [ ! -x "$VENV_PY" ] || ! "$VENV_PY" -c "$PYTHON_EXACT_PROBE" >/dev/null 2>&1; then
        if [ -e "$VENV_DIR" ] && [ ! -L "$VENV_DIR" ]; then
            log_warn "Recreating stale virtualenv at ${VENV_DIR} with Python 3.12"
            run_step "Recreating Python 3.12 virtualenv" uv venv --clear --python 3.12 "$VENV_DIR"
        else
            run_step "Creating Python 3.12 virtualenv" uv venv --python 3.12 "$VENV_DIR"
        fi
    fi
    run_step "Installing backend Python 3.12 dependencies" \
        uv pip install --python "$VENV_PY" -r "${BACKEND_DIR}/requirements.txt"
    run_step "Installing ONX Manager backend package" \
        uv pip install --python "$VENV_PY" --no-deps -e "$BACKEND_DIR"
else
    # Fallback when uv cannot be installed (exact Python 3.12 required, no 3.13/3.14 fallback)
    PY312=""
    for cmd in python3.12 python3 python; do
        if command -v "$cmd" >/dev/null 2>&1; then
            cand="$(command -v "$cmd")"
            if "$cand" -c "$PYTHON_EXACT_PROBE" >/dev/null 2>&1; then
                PY312="$cand"
                break
            fi
        fi
    done
    if [ -z "$PY312" ]; then
        echo "" >&2
        echo "  ✖ Python 3.12.x is required. onx-manager does not support Python 3.13/3.14." >&2
        echo "  Install Python 3.12 with one of: 'uv python install 3.12' (recommended)," >&2
        echo "  'brew install python@3.12' (macOS), or your distro's python3.12 package," >&2
        echo "  then re-run ./install.sh." >&2
        echo "" >&2
        exit 1
    fi
    if [ ! -x "$VENV_PY" ] || ! "$VENV_PY" -c "$PYTHON_EXACT_PROBE" >/dev/null 2>&1; then
        run_step "Creating Python 3.12 virtualenv" "$PY312" -m venv "$VENV_DIR"
    fi
    run_step "Installing backend Python 3.12 dependencies" \
        "$VENV_PY" -m pip install -r "${BACKEND_DIR}/requirements.txt"
    run_step "Installing ONX Manager backend package" \
        "$VENV_PY" -m pip install --no-deps -e "$BACKEND_DIR"
fi

# 3. Build static frontend SPA bundle if missing (zero Node.js runtime dependency afterward)
RUNTIME_DIR="${INSTALL_DIR}/.runtime"
NODE_RUNTIME_DIR="${RUNTIME_DIR}/node"
CLOUDFLARED_BIN_DIR="${RUNTIME_DIR}/bin"
CLOUDFLARED_BIN="${CLOUDFLARED_BIN_DIR}/cloudflared"
NODE_VERSION_FALLBACK="v22.14.0"

ensure_runtime_gitignored() {
    local gitignore="${INSTALL_DIR}/.gitignore"
    [ -f "$gitignore" ] || return 0
    if grep -qxF '.runtime/' "$gitignore" 2>/dev/null; then
        return 0
    fi
    {
        printf '\n'
        printf '# Isolated installer runtime (portable Node.js)\n'
        printf '.runtime/\n'
    } >> "$gitignore"
    log_info "Added .runtime/ to ${gitignore}"
}

node_version_supported() {
    command -v node >/dev/null 2>&1 || return 1
    local ver
    ver="$(node -v 2>/dev/null || true)"
    if [[ "$ver" =~ ^v(20|22)\.([0-9]+)\.[0-9]+$ ]]; then
        [[ "${BASH_REMATCH[1]}" == 20 && "${BASH_REMATCH[2]}" -ge 19 ]] ||
            [[ "${BASH_REMATCH[1]}" == 22 && "${BASH_REMATCH[2]}" -ge 13 ]]
    else
        return 1
    fi
}

system_node_ready() {
    command -v npm >/dev/null 2>&1 && node_version_supported
}

cloudflared_asset_name() {
    local os_name arch_name
    os_name="$(uname -s)"
    arch_name="$(uname -m)"
    case "$os_name" in
        Linux)
            case "$arch_name" in
                x86_64|amd64) printf '%s' 'cloudflared-linux-amd64' ;;
                aarch64|arm64) printf '%s' 'cloudflared-linux-arm64' ;;
                *) return 1 ;;
            esac
            ;;
        Darwin)
            case "$arch_name" in
                x86_64|amd64) printf '%s' 'cloudflared-darwin-amd64.tgz' ;;
                arm64|aarch64) printf '%s' 'cloudflared-darwin-arm64.tgz' ;;
                *) return 1 ;;
            esac
            ;;
        *) return 1 ;;
    esac
}

provision_portable_cloudflared() {
    local asset_name asset_url tmp_path
    if command -v cloudflared >/dev/null 2>&1; then
        log_ok "Using system cloudflared ($(command -v cloudflared))"
        return 0
    fi
    if [ -x "$CLOUDFLARED_BIN" ]; then
        log_ok "Portable cloudflared ready at ${CLOUDFLARED_BIN}"
        return 0
    fi
    if ! asset_name="$(cloudflared_asset_name)"; then
        log_warn "Unsupported OS/architecture for portable cloudflared."
        log_warn "Install it manually from https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/"
        return 1
    fi

    mkdir -p "$CLOUDFLARED_BIN_DIR"
    asset_url="https://github.com/cloudflare/cloudflared/releases/latest/download/${asset_name}"
    tmp_path="${CLOUDFLARED_BIN}.download"
    rm -f "$tmp_path"
    log_info "Downloading portable cloudflared (${asset_name})..."
    if ! download_file "$asset_url" "$tmp_path"; then
        rm -f "$tmp_path"
        log_warn "Failed to download ${asset_url}."
        log_warn "Cloudflare tunnels will require a manual cloudflared install."
        return 1
    fi

    case "$asset_name" in
        *.tgz)
            if ! tar -xzf "$tmp_path" -C "$CLOUDFLARED_BIN_DIR" cloudflared; then
                rm -f "$tmp_path"
                log_warn "Failed to extract ${asset_name}."
                log_warn "Cloudflare tunnels will require a manual cloudflared install."
                return 1
            fi
            rm -f "$tmp_path"
            ;;
        *)
            mv -f "$tmp_path" "$CLOUDFLARED_BIN"
            ;;
    esac

    if [ ! -s "$CLOUDFLARED_BIN" ]; then
        rm -f "$CLOUDFLARED_BIN"
        log_warn "Downloaded cloudflared binary is missing or empty."
        log_warn "Cloudflare tunnels will require a manual cloudflared install."
        return 1
    fi
    chmod +x "$CLOUDFLARED_BIN" 2>/dev/null || true
    if ! "$CLOUDFLARED_BIN" --version >/dev/null 2>&1; then
        rm -f "$CLOUDFLARED_BIN"
        log_warn "Downloaded cloudflared failed --version verification."
        log_warn "Cloudflare tunnels will require a manual cloudflared install."
        return 1
    fi
    printf "  %s[OK]%s Portable cloudflared ready\n" "${GREEN}" "${RESET}"
    return 0
}

resolve_node_version() {
    if [ -n "${ONX_NODE_VERSION:-}" ]; then
        printf '%s' "$ONX_NODE_VERSION"
        return 0
    fi
    local latest=""
    if command -v curl >/dev/null 2>&1; then
        latest="$(curl -fsSL https://nodejs.org/dist/index.json 2>/dev/null \
            | grep -oE '"version"[[:space:]]*:[[:space:]]*"v22\.[0-9]+\.[0-9]+"' \
            | head -n 1 \
            | sed -E 's/.*"(v22[0-9.]+)"/\1/' || true)"
    fi
    if [ -z "$latest" ]; then
        latest="$NODE_VERSION_FALLBACK"
    fi
    printf '%s' "$latest"
}

provision_portable_node() {
    local os_name arch_name node_os node_arch version archive_name archive_url shasums_url
    local archive_path shasums_path expected actual
    os_name="$(uname -s | tr '[:upper:]' '[:lower:]')"
    case "$os_name" in
        linux) node_os="linux" ;;
        darwin) node_os="darwin" ;;
        *)
            log_warn "Unsupported OS '$os_name'; cannot auto-provision portable Node.js."
            return 1
            ;;
    esac
    arch_name="$(uname -m)"
    case "$arch_name" in
        x86_64|amd64) node_arch="x64" ;;
        arm64|aarch64) node_arch="arm64" ;;
        *)
            log_warn "Unsupported architecture '$arch_name'; cannot auto-provision portable Node.js."
            return 1
            ;;
    esac

    local archive_ext="tar.xz"
    local tar_flag="-xJf"
    if [ "$node_os" = "linux" ] && ! command -v xz >/dev/null 2>&1; then
        archive_ext="tar.gz"
        tar_flag="-xzf"
        log_info "xz not found; using .tar.gz portable Node.js archive."
    fi

    version="$(resolve_node_version)"
    archive_name="node-${version}-${node_os}-${node_arch}.${archive_ext}"
    archive_url="https://nodejs.org/dist/${version}/${archive_name}"
    shasums_url="https://nodejs.org/dist/${version}/SHASUMS256.txt"
    archive_path="${RUNTIME_DIR}/${archive_name}"
    shasums_path="${RUNTIME_DIR}/SHASUMS256.txt"
    mkdir -p "$NODE_RUNTIME_DIR"

    log_info "Downloading portable Node.js ${version} (${node_os}-${node_arch})..."
    if ! download_file "$archive_url" "$archive_path"; then
        log_warn "Failed to download ${archive_url}"
        return 1
    fi
    if ! download_file "$shasums_url" "$shasums_path"; then
        log_warn "Failed to download ${shasums_url}"
        rm -f "$archive_path"
        return 1
    fi

    expected="$(awk -v name="$archive_name" '$2 == name { print $1; exit }' "$shasums_path" 2>/dev/null || true)"
    if [ -z "$expected" ]; then
        log_warn "Checksum entry for ${archive_name} not found in SHASUMS256.txt."
        rm -f "$archive_path" "$shasums_path"
        return 1
    fi
    if command -v sha256sum >/dev/null 2>&1; then
        actual="$(sha256sum "$archive_path" | awk '{ print $1 }')"
    elif command -v shasum >/dev/null 2>&1; then
        actual="$(shasum -a 256 "$archive_path" | awk '{ print $1 }')"
    else
        log_warn "No SHA-256 checksum tool (sha256sum or shasum) found."
        rm -f "$archive_path" "$shasums_path"
        return 1
    fi
    if [ "$actual" != "$expected" ]; then
        log_warn "SHA-256 checksum mismatch for ${archive_name} (expected ${expected}, got ${actual})."
        rm -f "$archive_path" "$shasums_path"
        return 1
    fi

    log_info "Extracting portable Node.js into ${NODE_RUNTIME_DIR}..."
    if ! tar "$tar_flag" "$archive_path" -C "$NODE_RUNTIME_DIR" --strip-components=1; then
        log_warn "Failed to extract ${archive_name}."
        rm -f "$archive_path" "$shasums_path"
        return 1
    fi
    rm -f "$archive_path" "$shasums_path"

    if [ ! -x "${NODE_RUNTIME_DIR}/bin/node" ]; then
        log_warn "Portable Node.js extraction did not produce bin/node."
        return 1
    fi
    export PATH="${NODE_RUNTIME_DIR}/bin:${PATH}"
    log_ok "Portable Node.js $("${NODE_RUNTIME_DIR}/bin/node" -v) ready at ${NODE_RUNTIME_DIR}"
    return 0
}

# Portable cloudflared powers Cloudflare tunnels without requiring system PATH edits.
set_stage 4 58
ensure_runtime_gitignored
provision_portable_cloudflared || true

set_stage 5 78

build_frontend() {
    local dist_index="${FRONTEND_DIR}/dist/index.html"
    if ! run_step "Installing frontend build dependencies" npm --prefix "$FRONTEND_DIR" ci --no-audit --no-fund; then
        log_warn "npm ci failed; falling back to npm install."
        if ! run_step "Installing frontend build dependencies (fallback)" npm --prefix "$FRONTEND_DIR" install --no-audit --no-fund; then
            return 1
        fi
    fi
    if ! run_step "Building production frontend SPA bundle" npm --prefix "$FRONTEND_DIR" run build; then
        return 1
    fi
    [ -f "$dist_index" ]
}

dist_index="${FRONTEND_DIR}/dist/index.html"
build_needed=0
if [ ! -f "$dist_index" ]; then
    build_needed=1
elif [ "$REBUILD_UI" -eq 1 ]; then
    if command -v npm >/dev/null 2>&1; then
        build_needed=1
    elif [ -x "${NODE_RUNTIME_DIR}/bin/npm" ]; then
        export PATH="${NODE_RUNTIME_DIR}/bin:${PATH}"
        build_needed=1
    else
        log_ok "Static frontend bundle present (rebuild skipped: npm unavailable)"
    fi
else
    log_ok "Static frontend bundle present (${FRONTEND_DIR}/dist)"
fi

if [ "$build_needed" -eq 1 ]; then
    ensure_runtime_gitignored

    if ! system_node_ready; then
        if command -v npm >/dev/null 2>&1; then
            log_warn "System Node.js does not meet the 20.19+/22.13+ floor; provisioning portable Node.js 22 LTS."
        else
            log_info "npm not found; provisioning portable Node.js 22 LTS."
        fi
        if ! provision_portable_node; then
            log_warn "Could not provision portable Node.js 22 LTS."
        fi
    else
        log_ok "Using system Node.js $(node -v) and npm"
    fi

    if system_node_ready; then
        if build_frontend; then
            printf "  %s[OK]%s Frontend UI built\n" "${GREEN}" "${RESET}"
        else
            log_warn "Frontend build failed. Install Node.js 22 LTS manually, then run:"
            log_warn "  npm --prefix \"${FRONTEND_DIR}\" ci --no-audit --no-fund"
            log_warn "  npm --prefix \"${FRONTEND_DIR}\" run build"
            log_warn "The backend will still start, but / will show build instructions."
        fi
    else
        log_warn "Node.js 22 LTS is not available and could not be provisioned automatically."
        log_warn "Install Node.js 22 LTS from https://nodejs.org/ and run:"
        log_warn "  npm --prefix \"${FRONTEND_DIR}\" ci --no-audit --no-fund"
        log_warn "  npm --prefix \"${FRONTEND_DIR}\" run build"
        log_warn "The backend will still start, but / will show build instructions."
    fi
fi

if [ ! -f "$dist_index" ]; then
    log_warn "Frontend UI bundle is missing: the backend will start, but / will show build instructions instead of the app."
fi

# 4. Generate missing 0600 secrets (never overwrite existing keys) & write .env
set_stage 6 90
CONFIG_DIR="${BACKEND_DIR}/config"
mkdir -p "$CONFIG_DIR" "${BACKEND_DIR}/data/servers" "${BACKEND_DIR}/data/backups"
chmod 700 "$CONFIG_DIR"

"$VENV_PY" - "$CONFIG_DIR" <<'PYEOF'
import os
import secrets
import sys
from pathlib import Path
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

cfg = Path(sys.argv[1])
jwt_path = cfg / "jwt_private_key.pem"
if not jwt_path.exists():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    )
    jwt_path.write_bytes(pem)
    os.chmod(jwt_path, 0o600)

backup_path = cfg / "backup_encryption_key.bin"
if not backup_path.exists():
    backup_path.write_bytes(os.urandom(32))
    os.chmod(backup_path, 0o600)

kek_path = cfg / "master_kek.key"
if not kek_path.exists():
    kek_path.write_text(secrets.token_hex(32) + "\n", encoding="ascii")
    os.chmod(kek_path, 0o600)
PYEOF
log_ok "Verified 0600 cryptographic keys in ${CONFIG_DIR}"

ENV_FILE="${INSTALL_DIR}/.env"
if [ ! -f "$ENV_FILE" ]; then
    cat > "$ENV_FILE" <<EOF
# Generated by ONX Manager installer
ONX_DEPLOYMENT_PROFILE=${MODE}
ONX_PANEL_BIND_HOST=${BIND_HOST}
ONX_PANEL_BIND_PORT=${PORT}
ONX_STATIC_DIR=${FRONTEND_DIR}/dist
ONX_DATABASE_URL=sqlite+aiosqlite:///${BACKEND_DIR}/data/onx.db
ONX_JWT_PRIVATE_KEY_PATH=${CONFIG_DIR}/jwt_private_key.pem
ONX_BACKUP_ENCRYPTION_KEY_PATH=${CONFIG_DIR}/backup_encryption_key.bin
ONX_MASTER_KEK_FILE=${CONFIG_DIR}/master_kek.key
EOF
    chmod 600 "$ENV_FILE"
    log_ok "Created environment configuration at ${ENV_FILE}"
else
    # Append deployment profile / static dir if not already configured
    grep -q '^ONX_DEPLOYMENT_PROFILE=' "$ENV_FILE" || echo "ONX_DEPLOYMENT_PROFILE=${MODE}" >> "$ENV_FILE"
    grep -q '^ONX_STATIC_DIR=' "$ENV_FILE" || echo "ONX_STATIC_DIR=${FRONTEND_DIR}/dist" >> "$ENV_FILE"
    grep -q '^ONX_MASTER_KEK' "$ENV_FILE" || echo "ONX_MASTER_KEK_FILE=${CONFIG_DIR}/master_kek.key" >> "$ENV_FILE"
    log_ok "Preserved existing ${ENV_FILE} (ensured profile & static config)"
fi

# 5. Run database migrations
run_step "Running Alembic database migrations" bash -c "
    set -a
    [ -f '${ENV_FILE}' ] && . '${ENV_FILE}'
    set +a
    cd '${BACKEND_DIR}' && '${VENV_DIR}/bin/alembic' upgrade head
"

# 6. Install 'onx' CLI wrapper
set_stage 7 100
if [ "$(uname -s)" = Linux ]; then
    install -d -m 0700 "${INSTALL_DIR}/.onx-update"
    (umask 077; touch "${INSTALL_DIR}/.onx-update/native-v1")
    if [ "$(id -u)" -eq 0 ] && [ -n "${SUDO_USER:-}" ]; then
        chown "$SUDO_USER" "${INSTALL_DIR}/.onx-update" "${INSTALL_DIR}/.onx-update/native-v1"
    fi
fi
write_onx_cli() {
    local target="$1"
    cat > "$target" <<EOF
#!/usr/bin/env bash
set -euo pipefail
ONX_HOME="${INSTALL_DIR}"
VENV_PY="\${ONX_HOME}/backend/.venv/bin/python"
ENV_FILE="\${ONX_HOME}/.env"
MODE="${MODE}"
PORT="${PORT}"

if [ -f "\$ENV_FILE" ]; then
    set -a
    # shellcheck disable=SC1090
    . "\$ENV_FILE"
    set +a
fi

cmd="\${1:-start}"
[ \$# -gt 0 ] && shift || true

use_systemd() {
    command -v systemctl >/dev/null 2>&1 || return 1
    if [ -f /etc/systemd/system/onx-manager.service ]; then
        echo "system"
        return 0
    elif [ -f "\${HOME}/.config/systemd/user/onx-manager.service" ]; then
        echo "user"
        return 0
    fi
    return 1
}

svc_ctl() {
    local scope="\$(use_systemd || true)"
    if [ "\$scope" = "system" ]; then
        if [ "\$(id -u)" -eq 0 ]; then
            systemctl "\$@" onx-manager.service
        else
            sudo systemctl "\$@" onx-manager.service
        fi
    elif [ "\$scope" = "user" ]; then
        systemctl --user "\$@" onx-manager.service
    else
        return 1
    fi
}

case "\$cmd" in
    start)
        if svc_ctl start 2>/dev/null; then
            echo "ONX Manager started via systemd."
        else
            exec "\$VENV_PY" "\${ONX_HOME}/launcher.py" --backend-only --headless --profile "\${ONX_DEPLOYMENT_PROFILE:-\$MODE}" --port "\${ONX_PANEL_BIND_PORT:-\$PORT}" "\$@"
        fi
        ;;
    stop)
        if svc_ctl stop 2>/dev/null; then
            echo "ONX Manager stopped."
        else
            exec "\$VENV_PY" "\${ONX_HOME}/launcher.py" --stop "\$@"
        fi
        ;;
    restart)
        if svc_ctl restart 2>/dev/null; then
            echo "ONX Manager restarted."
        else
            exec "\$VENV_PY" "\${ONX_HOME}/launcher.py" --restart --backend-only --headless --profile "\${ONX_DEPLOYMENT_PROFILE:-\$MODE}" --port "\${ONX_PANEL_BIND_PORT:-\$PORT}" "\$@"
        fi
        ;;
    status)
        if svc_ctl status --no-pager 2>/dev/null; then
            true
        else
            exec "\$VENV_PY" "\${ONX_HOME}/launcher.py" --status "\$@"
        fi
        ;;
    logs)
        scope="\$(use_systemd || true)"
        if [ "\$scope" = "system" ]; then
            exec journalctl -u onx-manager.service -n 100 -f
        elif [ "\$scope" = "user" ]; then
            exec journalctl --user -u onx-manager.service -n 100 -f
        else
            exec "\$VENV_PY" "\${ONX_HOME}/launcher.py" --logs "\$@"
        fi
        ;;
    open)
        if ! curl -fsS "http://127.0.0.1:\${ONX_PANEL_BIND_PORT:-\$PORT}/health" >/dev/null 2>&1; then
            "\$VENV_PY" "\${ONX_HOME}/launcher.py" --backend-only --headless --profile "\${ONX_DEPLOYMENT_PROFILE:-\$MODE}" --port "\${ONX_PANEL_BIND_PORT:-\$PORT}" || true
        fi
        url="http://127.0.0.1:\${ONX_PANEL_BIND_PORT:-\$PORT}/"
        if command -v xdg-open >/dev/null 2>&1; then
            xdg-open "\$url" >/dev/null 2>&1 &
        elif command -v open >/dev/null 2>&1; then
            open "\$url" >/dev/null 2>&1 &
        else
            echo "Open ONX Manager in your browser: \$url"
        fi
        ;;
    update)
        exec "\$VENV_PY" "\${ONX_HOME}/launcher.py" update "\$@"
        ;;
    version)
        exec "\$VENV_PY" "\${ONX_HOME}/launcher.py" update status
        ;;
    help|--help|-h)
        echo "Usage: onx {start|stop|restart|status|logs|open|update|version}"
        ;;
    *)
        exec "\$VENV_PY" "\${ONX_HOME}/launcher.py" "\$cmd" "\$@"
        ;;
esac
EOF
    chmod 0755 "$target"
}

if [ "$MODE" = "vps" ] && [ -w /usr/local/bin ]; then
    ONX_BIN="/usr/local/bin/onx"
    write_onx_cli "$ONX_BIN"
elif [ "$MODE" = "vps" ] && command -v sudo >/dev/null 2>&1 && [ "$(uname -s)" = "Linux" ]; then
    TMP_CLI="$(mktemp)"
    write_onx_cli "$TMP_CLI"
    if sudo install -m 0755 "$TMP_CLI" /usr/local/bin/onx 2>/dev/null; then
        ONX_BIN="/usr/local/bin/onx"
        rm -f "$TMP_CLI"
    else
        rm -f "$TMP_CLI"
        mkdir -p "${HOME}/.local/bin"
        ONX_BIN="${HOME}/.local/bin/onx"
        write_onx_cli "$ONX_BIN"
    fi
else
    mkdir -p "${HOME}/.local/bin"
    ONX_BIN="${HOME}/.local/bin/onx"
    write_onx_cli "$ONX_BIN"
fi
log_ok "Installed CLI command: ${ONX_BIN}"

# 7. Mode-specific integration (systemd for VPS vs .desktop app icon for Local)
if [ "$MODE" = "vps" ]; then
    if [ "$(uname -s)" = "Linux" ] && command -v systemctl >/dev/null 2>&1; then
        ONX_SERVICE_USER="${SUDO_USER:-$(id -un)}"
        # Note: systemd parses WorkingDirectory and EnvironmentFile literally (unquoted, supporting spaces),
        # while ExecStart splits on whitespace and requires double quotes around paths containing spaces.
        UNIT_CONTENT="[Unit]
Description=ONX Manager Server Panel
After=network.target docker.service
Wants=network-online.target

[Service]
Type=simple
User=${ONX_SERVICE_USER}
WorkingDirectory=${BACKEND_DIR}
EnvironmentFile=${ENV_FILE}
ExecStart=\"${VENV_DIR}/bin/python\" \"${BACKEND_DIR}/app/services/native_update.py\" serve --host ${BIND_HOST} --port ${PORT}
Restart=on-failure
RestartSec=5
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
"
        if [ "$(id -u)" -eq 0 ] || command -v sudo >/dev/null 2>&1; then
            TMP_UNIT="$(mktemp)"
            printf "%s" "$UNIT_CONTENT" > "$TMP_UNIT"
            if run_as_root_cmd install -m 0644 "$TMP_UNIT" /etc/systemd/system/onx-manager.service 2>/dev/null; then
                rm -f "$TMP_UNIT"
                run_as_root_cmd systemctl daemon-reload || true
                run_as_root_cmd systemctl enable --now onx-manager.service || true
                log_ok "Installed and enabled systemd service: onx-manager.service"
            else
                rm -f "$TMP_UNIT"
            fi
        else
            mkdir -p "${HOME}/.config/systemd/user"
            USER_UNIT_CONTENT="$(printf "%s" "$UNIT_CONTENT" | sed '/^User=/d; s/^WantedBy=multi-user\.target$/WantedBy=default.target/')"
            printf "%s\n" "$USER_UNIT_CONTENT" > "${HOME}/.config/systemd/user/onx-manager.service"
            systemctl --user daemon-reload >/dev/null 2>&1 || true
            systemctl --user enable --now onx-manager.service >/dev/null 2>&1 || true
            log_ok "Installed user systemd service: ~/.config/systemd/user/onx-manager.service"
        fi
    else
        log_warn "systemd not detected — start manually with: onx start"
    fi
else
    # Local / Desktop mode: auto-link standard AppImage discovery path if installed elsewhere
    STANDARD_LOCAL_DIR="${HOME}/.local/share/onx-manager"
    if [ "$INSTALL_DIR" != "$STANDARD_LOCAL_DIR" ]; then
        if [ -L "$STANDARD_LOCAL_DIR" ] || [ ! -e "$STANDARD_LOCAL_DIR" ]; then
            mkdir -p "${HOME}/.local/share"
            ln -sfn "$INSTALL_DIR" "$STANDARD_LOCAL_DIR"
            log_ok "Linked Desktop AppImage path: ${STANDARD_LOCAL_DIR} -> ${INSTALL_DIR}"
        else
            log_warn "Standard path ${STANDARD_LOCAL_DIR} already exists (not a symlink); leaving it untouched."
            log_warn "Set ONX_INSTALL_DIR=\"${INSTALL_DIR}\" if launching via the standalone ONX Desktop AppImage."
        fi
    fi

    # Install icon + .desktop entry on Linux only (skip macOS / Darwin)
    if [ "$(uname -s)" = "Linux" ]; then
        ICON_DIR="${HOME}/.local/share/icons/hicolor/scalable/apps"
        APP_DIR="${HOME}/.local/share/applications"
        mkdir -p "$ICON_DIR" "$APP_DIR"
        if [ -f "${INSTALL_DIR}/desktop/assets/icon.svg" ]; then
            cp "${INSTALL_DIR}/desktop/assets/icon.svg" "${ICON_DIR}/onx-manager.svg"
        fi
        cat > "${APP_DIR}/onx-manager.desktop" <<EOF
[Desktop Entry]
Type=Application
Version=1.0
Name=ONX Manager
Comment=Self-hosted Minecraft Server Panel
Exec="${ONX_BIN}" open
Icon=onx-manager
Terminal=false
Categories=Game;Utility;
StartupNotify=true
EOF
        chmod 0644 "${APP_DIR}/onx-manager.desktop"
        log_ok "Installed desktop launcher: ${APP_DIR}/onx-manager.desktop"
    fi
fi

echo ""
printf "  %s══════════════════════════════════════════════════════%s\n" "${DIM}" "${RESET}"
printf "  %sONX Manager installed successfully (%s mode)%s\n" "${GREEN}${BOLD}" "$MODE" "${RESET}"
echo ""
if [ "$MODE" = "vps" ]; then
    echo "  Panel URL (open in your browser or connect from the ONX Desktop app):"
    echo "    http://<your-server-ip>:${PORT}/"
    echo ""
    echo "  One-Time Setup Token (valid 30 minutes for creating the first Owner account):"
    echo "    onx logs"
    echo "    # or: journalctl -u onx-manager -n 40"
    echo "    # or: cat \"${INSTALL_DIR}/backend/config/.bootstrap_token\""
    echo "    (If the token expires, run 'onx restart' to generate a fresh one.)"
    echo ""
    echo "  Security & Networking:"
    echo "    Open TCP port ${PORT} in your VPS firewall, or better, place HTTPS"
    echo "    in front of it via a reverse proxy (Caddy/Nginx) or Cloudflare Tunnel."
    echo ""
    echo "  Manage service:"
    echo "    onx status | start | stop | restart | logs | update"
else
    if [ "$(uname -s)" = "Linux" ]; then
        echo "  Start the local panel and open http://127.0.0.1:${PORT}/ from your application menu ('ONX Manager') or run:"
    else
        echo "  Start the local panel and open http://127.0.0.1:${PORT}/ by running:"
    fi
    echo "    onx open"
    if [[ ":${PATH}:" != *":$(dirname "$ONX_BIN"):"* ]]; then
        echo ""
        echo "  Note: $(dirname "$ONX_BIN") is not currently on your PATH. Run directly with:"
        echo "    \"${ONX_BIN}\" open"
    fi
fi
if [ "$DOCKER_STATUS" != "running" ]; then
    echo ""
    if [ "$DOCKER_STATUS" = "needs_relogin" ]; then
        log_warn "Docker requires a new login session for /var/run/docker.sock group access."
        log_warn "Log out and back in (or run: newgrp docker) before creating Minecraft servers."
    elif [ "$DOCKER_STATUS" = "permission_denied" ]; then
        log_warn "Docker is installed, but the current user lacks permission to access the Docker socket."
        log_warn "Verify Docker Desktop / socket permissions before creating Minecraft servers."
    elif [ "$DOCKER_STATUS" = "not_running" ]; then
        log_warn "Docker is installed, but the Docker daemon is not running yet."
        log_warn "Start Docker before creating Minecraft servers."
    else
        log_warn "Docker is not installed yet — the panel UI will open, but Minecraft servers require Docker."
        log_warn "Install Docker and ensure your user can access it before creating servers."
    fi
fi
printf "  %s══════════════════════════════════════════════════════%s\n" "${DIM}" "${RESET}"
echo ""
