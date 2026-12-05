#!/usr/bin/env bash
# btcedu production deployment setup
# Installs system deps, configures .env + API keys, sets up systemd services,
# and configures Caddy reverse proxy.
#
# Run from: /home/pi/AI-Startup-Lab/bitcoin-education
# Idempotent: safe to re-run — only installs/configures what's missing.
set -euo pipefail

PROJ="/home/pi/AI-Startup-Lab/bitcoin-education"
VENV="$PROJ/.venv"
DEPLOY="$PROJ/deploy"

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

ok()   { echo -e "  ${GREEN}✓${NC} $1"; }
warn() { echo -e "  ${YELLOW}⚠${NC} $1"; }
err()  { echo -e "  ${RED}✗${NC} $1"; }

# Helper: Key in .env setzen (ersetzt Platzhalter oder leeren Wert)
set_env_key() {
  local key="$1" value="$2"
  if grep -q "^${key}=" "$PROJ/.env"; then
    sed -i "s|^${key}=.*|${key}=${value}|" "$PROJ/.env"
  else
    echo "${key}=${value}" >> "$PROJ/.env"
  fi
}

# Helper: Prüfe ob Key in .env gesetzt ist (nicht leer, nicht Platzhalter)
key_is_set() {
  local key="$1"
  local val
  val=$(grep "^${key}=" "$PROJ/.env" 2>/dev/null | cut -d'=' -f2- | xargs 2>/dev/null || true)
  [[ -n "$val" && "$val" != "sk-ant-xxx" && "$val" != "sk-xxx" && "$val" != '""' && "$val" != "''" ]]
}

# Unattended when asked to, or when nobody could answer a prompt (run.sh from
# a timer or the roadmap autopilot): prompts are skipped, root never waits.
if [[ "${UNATTENDED:-0}" == "1" || ! -t 0 ]]; then UNATTENDED=1; else UNATTENDED=0; fi

as_root() {
  if [[ "$UNATTENDED" == "1" ]]; then sudo -n "$@"; else sudo "$@"; fi
}

# A held dpkg lock or a config-file question must not stall the run. No hard
# timeout: killing dpkg mid-install leaves it broken for every later apt call.
apt_get() {
  as_root env DEBIAN_FRONTEND=noninteractive apt-get -y -q \
    -o Dpkg::Lock::Timeout=120 \
    -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold "$@"
}

# ask VAR "Prompt": one line of input, or VAR left empty when unattended.
ask() {
  printf -v "$1" '%s' ""
  [[ "$UNATTENDED" == "1" ]] && return 0
  echo -n "$2"
  read -r "${1?}" || true
}

echo ""
echo "=== btcedu production setup ==="
echo ""

if [[ "$UNATTENDED" == "1" ]]; then
  # Same window as run.sh: replacing units and reloading systemd would hit the broadcast.
  _now=$(date +%H%M)
  if (( 10#$_now >= 1930 && 10#$_now <= 2330 )) && [[ "${ALLOW_BROADCAST_WINDOW:-0}" != "1" ]]; then
    err "Nicht zwischen 19:30 und 23:30 (Sendung) — danach erneut, oder ALLOW_BROADCAST_WINDOW=1"
    exit 1
  fi
  if ! sudo -n true 2>/dev/null; then
    err "Unbeaufsichtigt nur mit sudo ohne Passwort — interaktiv starten: bash deploy/setup-web.sh"
    exit 1
  fi
  warn "Unbeaufsichtigt: Eingaben werden übersprungen, fehlende Werte stehen in der Zusammenfassung"
fi

# ═══════════════════════════════════════════════════════════════════
# 0/7  System-Abhängigkeiten
# ═══════════════════════════════════════════════════════════════════
echo "[0/7] System-Abhängigkeiten..."

# ffmpeg
if command -v ffmpeg &>/dev/null; then
  ok "ffmpeg $(ffmpeg -version 2>&1 | head -1 | cut -d' ' -f3)"
else
  warn "ffmpeg wird installiert..."
  apt_get update
  apt_get install ffmpeg
  ok "ffmpeg installiert"
fi

# sqlite3
if command -v sqlite3 &>/dev/null; then
  ok "sqlite3 vorhanden"
else
  warn "sqlite3 wird installiert..."
  apt_get install sqlite3
  ok "sqlite3 installiert"
fi

# Fonts für Video-Rendering (RENDER_FONT und die Overlay-Schriften)
# Auf Dateinamen prüfen statt auf Familiennamen: die Render-Settings benennen
# konkrete Schnitte, und nur deren Dateien stellen sicher, dass find_font_path()
# nicht auf DejaVu zurückfällt. Roboto Condensed fehlte hier bisher ganz.
missing_fonts=()
fc-list 2>/dev/null | grep -q "NotoSans-Bold\.ttf" || missing_fonts+=("fonts-noto-core")
fc-list 2>/dev/null | grep -q "RobotoCondensed-Bold\.ttf" || missing_fonts+=("fonts-roboto-unhinted")

if [ ${#missing_fonts[@]} -eq 0 ]; then
  ok "Render-Fonts vorhanden (NotoSans, Roboto Condensed)"
else
  warn "Fonts werden installiert: ${missing_fonts[*]}"
  apt_get install "${missing_fonts[@]}" 2>/dev/null || true
  fc-cache -f 2>/dev/null || true
  for f in "NotoSans-Bold.ttf" "RobotoCondensed-Bold.ttf"; do
    if fc-list 2>/dev/null | grep -q "$f"; then
      ok "$f installiert"
    else
      warn "$f fehlt — Overlays fallen auf DejaVu zurück"
    fi
  done
fi

# ═══════════════════════════════════════════════════════════════════
# 1/7  Python venv & Packages
# ═══════════════════════════════════════════════════════════════════
echo "[1/7] Python venv & Packages..."

if [ ! -d "$VENV" ]; then
  warn "Virtual environment nicht gefunden — wird erstellt..."
  python3 -m venv "$VENV"
  ok "venv erstellt: $VENV"
fi

# Web dependencies (gunicorn + flask)
if ! "$VENV/bin/python" -c "import gunicorn" 2>/dev/null; then
  warn "Web-Dependencies werden installiert..."
  "$VENV/bin/pip" install -q -e ".[web]"
fi
ok "gunicorn $("$VENV/bin/gunicorn" --version 2>&1 | head -1)"

# YouTube dependencies
if "$VENV/bin/python" -c "import googleapiclient" 2>/dev/null; then
  ok "YouTube Packages vorhanden"
else
  warn "YouTube Packages werden installiert..."
  "$VENV/bin/pip" install -q -e ".[youtube]" 2>/dev/null \
    && ok "YouTube Packages installiert" \
    || warn "YouTube Packages konnten nicht installiert werden"
fi

# ═══════════════════════════════════════════════════════════════════
# 2/7  .env Datei & API Keys
# ═══════════════════════════════════════════════════════════════════
echo "[2/7] .env Konfiguration..."

if [[ -f "$PROJ/.env" ]]; then
  ok ".env existiert"
else
  if [[ -f "$PROJ/.env.example" ]]; then
    cp "$PROJ/.env.example" "$PROJ/.env"
    ok ".env aus .env.example erstellt"
  else
    touch "$PROJ/.env"
    warn ".env neu erstellt (kein .env.example gefunden)"
  fi
fi

# Pipeline Version
current_pv=$(grep "^PIPELINE_VERSION=" "$PROJ/.env" 2>/dev/null | cut -d'=' -f2 || echo "1")
if [[ "$current_pv" == "2" ]]; then
  ok "PIPELINE_VERSION=2"
else
  set_env_key "PIPELINE_VERSION" "2"
  ok "PIPELINE_VERSION auf 2 gesetzt"
fi

echo ""
echo "  API Keys konfigurieren (Enter = überspringen):"
echo ""

# Anthropic
if key_is_set "ANTHROPIC_API_KEY"; then
  ok "ANTHROPIC_API_KEY gesetzt"
else
  ask _key "  Anthropic API Key (sk-ant-...): "
  if [[ -n "$_key" ]]; then
    set_env_key "ANTHROPIC_API_KEY" "$_key"
    ok "ANTHROPIC_API_KEY gesetzt"
  else
    warn "ANTHROPIC_API_KEY übersprungen (nötig für: correct, translate, adapt, chapterize)"
  fi
fi

# OpenAI
if key_is_set "OPENAI_API_KEY"; then
  ok "OPENAI_API_KEY gesetzt"
else
  ask _key "  OpenAI API Key (sk-...): "
  if [[ -n "$_key" ]]; then
    set_env_key "OPENAI_API_KEY" "$_key"
    ok "OPENAI_API_KEY gesetzt"
  else
    warn "OPENAI_API_KEY übersprungen (nötig für: Whisper + DALL-E 3)"
  fi
fi

# ElevenLabs API Key
if key_is_set "ELEVENLABS_API_KEY"; then
  ok "ELEVENLABS_API_KEY gesetzt"
else
  echo ""
  echo "  ElevenLabs (TTS / Sprachausgabe):"
  echo "    → Account: https://elevenlabs.io"
  echo "    → API Key: https://elevenlabs.io/app/settings/api-keys"
  ask _key "  ElevenLabs API Key: "
  if [[ -n "$_key" ]]; then
    set_env_key "ELEVENLABS_API_KEY" "$_key"
    ok "ELEVENLABS_API_KEY gesetzt"
  else
    warn "ELEVENLABS_API_KEY übersprungen (nötig für: TTS Stage)"
  fi
fi

# ElevenLabs Voice ID
if key_is_set "ELEVENLABS_VOICE_ID"; then
  ok "ELEVENLABS_VOICE_ID gesetzt"
else
  echo "    → Voice Library: https://elevenlabs.io/app/voice-library"
  echo "    → Empfehlung: Türkischsprachige Stimme"
  ask _key "  ElevenLabs Voice ID: "
  if [[ -n "$_key" ]]; then
    set_env_key "ELEVENLABS_VOICE_ID" "$_key"
    ok "ELEVENLABS_VOICE_ID gesetzt"
  else
    warn "ELEVENLABS_VOICE_ID übersprungen (nötig für: TTS Stage)"
  fi
fi

# Podcast YouTube Channel ID
if key_is_set "PODCAST_YOUTUBE_CHANNEL_ID"; then
  ok "PODCAST_YOUTUBE_CHANNEL_ID gesetzt"
else
  ask _key "  YouTube Channel ID des Quell-Podcasts (UC...): "
  if [[ -n "$_key" ]]; then
    set_env_key "PODCAST_YOUTUBE_CHANNEL_ID" "$_key"
    ok "PODCAST_YOUTUBE_CHANNEL_ID gesetzt"
  else
    warn "PODCAST_YOUTUBE_CHANNEL_ID übersprungen"
  fi
fi

# ═══════════════════════════════════════════════════════════════════
# 3/7  YouTube OAuth (optional)
# ═══════════════════════════════════════════════════════════════════
echo ""
echo "[3/7] YouTube OAuth..."

if [[ -f "$PROJ/data/client_secret.json" ]]; then
  ok "data/client_secret.json vorhanden"
  if [[ -f "$PROJ/data/.youtube_credentials.json" ]]; then
    ok "YouTube OAuth Credentials vorhanden"
  else
    ask _do_auth "  OAuth Token erstellen? (j/N): "
    if [[ "$_do_auth" =~ ^[jJyY]$ ]]; then
      "$VENV/bin/btcedu" youtube-auth \
        && ok "YouTube OAuth erfolgreich" \
        || warn "YouTube OAuth fehlgeschlagen"
    else
      warn "YouTube OAuth übersprungen — später: btcedu youtube-auth"
    fi
  fi
else
  warn "data/client_secret.json fehlt — YouTube-Upload nicht möglich"
  echo "    → Google Cloud Console → YouTube Data API v3 → OAuth Desktop Client"
  echo "    → JSON nach data/client_secret.json, dann Skript erneut ausführen"
fi

# ═══════════════════════════════════════════════════════════════════
# 4/7  Systemd Services installieren
# ═══════════════════════════════════════════════════════════════════
echo "[4/7] Systemd Services..."

UNITS=(
    btcedu-web.service
    btcedu-detect.service
    btcedu-detect.timer
    btcedu-run.service
    btcedu-run.timer
    btcedu-media-sync.service
    btcedu-media-sync.timer
)
for unit in "${UNITS[@]}"; do
  as_root cp "$DEPLOY/$unit" /etc/systemd/system/
  ok "$unit"
done
as_root systemctl daemon-reload
ok "systemd reloaded"

# ═══════════════════════════════════════════════════════════════════
# 5/7  Services & Timers aktivieren
# ═══════════════════════════════════════════════════════════════════
echo "[5/7] Services aktivieren..."
as_root systemctl enable btcedu-web.service
as_root systemctl enable btcedu-detect.timer
as_root systemctl enable btcedu-run.timer
as_root systemctl enable btcedu-media-sync.timer
ok "btcedu-web, btcedu-detect.timer, btcedu-run.timer enabled"

# ═══════════════════════════════════════════════════════════════════
# 6/7  Caddy Basic Auth
# ═══════════════════════════════════════════════════════════════════
echo "[6/7] Caddy Basic Auth..."

if [[ "$UNATTENDED" == "1" ]]; then
  warn "Caddy Basic Auth übersprungen (unbeaufsichtigt) — interaktiv nachholen"
elif command -v caddy &>/dev/null; then
  echo "  Passwort für Dashboard (User: pi):"
  read -r -s -p "  Password: " PASSWORD
  echo ""
  HASH=$(caddy hash-password --plaintext "$PASSWORD")
  ok "Hash generiert"
  echo ""
  echo "  Caddyfile aktualisieren — Block in sahimi.app { } einfügen:"
  echo ""
  echo "    redir /dashboard /dashboard/ permanent"
  echo "    @dashboard path /dashboard/*"
  echo "    handle @dashboard {"
  echo "        uri strip_prefix /dashboard"
  echo "        basicauth {"
  echo "            pi $HASH"
  echo "        }"
  echo "        reverse_proxy 127.0.0.1:8091"
  echo "    }"
  echo "    header {"
  echo "        X-Content-Type-Options nosniff"
  echo "        X-Frame-Options DENY"
  echo "        Referrer-Policy no-referrer"
  echo "    }"
  echo ""
else
  warn "caddy nicht installiert — Basic Auth manuell einrichten"
fi

# ═══════════════════════════════════════════════════════════════════
# 7/7  Services starten & Zusammenfassung
# ═══════════════════════════════════════════════════════════════════
echo "[7/7] Services starten..."
as_root systemctl start btcedu-web.service
as_root systemctl start btcedu-detect.timer
as_root systemctl start btcedu-run.timer
as_root systemctl start btcedu-media-sync.timer
ok "Alle Services gestartet"

echo ""
echo "═══════════════════════════════════════════════════"
echo "  Zusammenfassung"
echo "═══════════════════════════════════════════════════"
echo ""

all_ok=true

_check() {
  local label="$1" ok_cond="$2"
  if eval "$ok_cond"; then
    ok "$label"
  else
    err "$label"
    all_ok=false
  fi
}

_check "PIPELINE_VERSION=2"         'grep -q "^PIPELINE_VERSION=2" "$PROJ/.env" 2>/dev/null'
_check "ANTHROPIC_API_KEY"          'key_is_set ANTHROPIC_API_KEY'
_check "OPENAI_API_KEY"             'key_is_set OPENAI_API_KEY'
_check "ELEVENLABS_API_KEY"         'key_is_set ELEVENLABS_API_KEY'
_check "ELEVENLABS_VOICE_ID"        'key_is_set ELEVENLABS_VOICE_ID'
_check "PODCAST_YOUTUBE_CHANNEL_ID" 'key_is_set PODCAST_YOUTUBE_CHANNEL_ID'
_check "ffmpeg"                     'command -v ffmpeg &>/dev/null'
_check "Font (Noto)"                'fc-list 2>/dev/null | grep -qi noto'
_check "btcedu-web"                 'systemctl is-active btcedu-web &>/dev/null'
_check "btcedu-detect.timer"        'systemctl is-active btcedu-detect.timer &>/dev/null'
_check "btcedu-run.timer"           'systemctl is-active btcedu-run.timer &>/dev/null'

echo ""
if [[ "$all_ok" == "true" ]]; then
  ok "Alles konfiguriert!"
else
  warn "Fehlende Einträge oben nachholen, dann erneut ausführen."
fi

echo ""
echo "  Timer:     sudo systemctl list-timers btcedu-*"
echo "  Logs:      sudo journalctl -u btcedu-web -f"
echo "  Dashboard: https://sahimi.app/dashboard/"
echo "  Caddy:     sudo systemctl reload caddy"
echo ""
