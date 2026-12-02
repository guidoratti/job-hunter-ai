#!/usr/bin/env bash
# Job Hunter AI — One-Command macOS & Linux Installer
# Copy & paste in Terminal:
#   curl -fsSL https://raw.githubusercontent.com/guidoratti/job-hunter-ai/main/install.sh | bash
set -e

# Ensure Homebrew & Python.org paths are visible on Apple Silicon (M1-M4) & Intel Macs
export PATH="/opt/homebrew/bin:/usr/local/bin:/Library/Frameworks/Python.framework/Versions/3.12/bin:/Library/Frameworks/Python.framework/Versions/3.11/bin:$PATH"

echo ""
echo "=============================================="
echo "   🎯 Job Hunter AI — macOS / Linux Installer"
echo "=============================================="
echo ""

OS_NAME="$(uname -s)"
REPO_URL="https://github.com/guidoratti/job-hunter-ai.git"
INSTALL_DIR="$HOME/JobHunterAI"

# 1. Check git (trigger macOS Command Line Tools if missing)
if ! command -v git >/dev/null 2>&1; then
  echo "⚙️  git was not found (required to download Job Hunter AI)."
  if [ "$OS_NAME" = "Darwin" ]; then
    echo "Opening Apple Command Line Tools installer..."
    xcode-select --install || true
    echo ""
    echo "👉 Please click 'Install' in the macOS popup, wait for it to finish, then re-run this same one-line command."
    exit 0
  elif command -v apt-get >/dev/null 2>&1; then
    sudo apt-get update && sudo apt-get install -y git
  else
    echo "❌ Please install git and re-run this command."
    exit 1
  fi
fi

# 2. Pick the best Python available (prefer 3.10+, auto-install via Homebrew if available, fallback to macOS 3.9 + backport)
PYTHON_BIN=""
for cand in python3.13 python3.12 python3.11 python3.10; do
  if command -v "$cand" >/dev/null 2>&1; then
    PYTHON_BIN="$(command -v "$cand")"
    break
  fi
done

if [ -z "$PYTHON_BIN" ]; then
  if [ "$OS_NAME" = "Darwin" ] && command -v brew >/dev/null 2>&1; then
    echo "🍺 Installing Python 3.12 via Homebrew..."
    brew install python@3.12 || true
    if command -v python3.12 >/dev/null 2>&1; then
      PYTHON_BIN="$(command -v python3.12)"
    fi
  elif command -v apt-get >/dev/null 2>&1 && ! command -v python3 >/dev/null 2>&1; then
    sudo apt-get update && sudo apt-get install -y python3 python3-venv python3-pip
  fi
fi

if [ -z "$PYTHON_BIN" ] && command -v python3 >/dev/null 2>&1; then
  PYTHON_BIN="$(command -v python3)"
fi

if [ -z "$PYTHON_BIN" ]; then
  echo "❌ Python 3 was not found. Install Python 3.12 from https://www.python.org/downloads/ and re-run."
  exit 1
fi
echo "✅ Using Python: $PYTHON_BIN ($("$PYTHON_BIN" --version))"

# 3. Clone or safely update repository
if [ -d "$INSTALL_DIR/.git" ]; then
  echo "🔄 Updating existing installation in $INSTALL_DIR ..."
  cd "$INSTALL_DIR"
  git pull --rebase --autostash origin main || git pull origin main
else
  echo "⬇️  Downloading Job Hunter AI into $INSTALL_DIR ..."
  git clone "$REPO_URL" "$INSTALL_DIR"
  cd "$INSTALL_DIR"
fi

chmod +x setup.sh run.sh install.sh

# 4. Create virtual environment, install dependencies & Playwright Chromium
PYTHON_BIN="$PYTHON_BIN" ./setup.sh

# 5. Create Spotlight-searchable macOS App (/Applications or ~/Applications) + Desktop shortcut
if [ "$OS_NAME" = "Darwin" ]; then
  # Pick /Applications if writable, otherwise ~/Applications (both are indexed by Spotlight Cmd+Space!)
  APP_ROOT="/Applications"
  if [ ! -w "$APP_ROOT" ]; then
    APP_ROOT="$HOME/Applications"
    mkdir -p "$APP_ROOT"
  fi
  APP_BUNDLE="$APP_ROOT/Job Hunter AI.app"
  rm -rf "$APP_BUNDLE"
  mkdir -p "$APP_BUNDLE/Contents/MacOS" "$APP_BUNDLE/Contents/Resources"

  cat > "$APP_BUNDLE/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key>
  <string>Job Hunter AI</string>
  <key>CFBundleDisplayName</key>
  <string>Job Hunter AI</string>
  <key>CFBundleIdentifier</key>
  <string>com.guidoratti.jobhunterai</string>
  <key>CFBundleVersion</key>
  <string>1.0</string>
  <key>CFBundleShortVersionString</key>
  <string>1.0</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleExecutable</key>
  <string>launcher</string>
  <key>CFBundleIconFile</key>
  <string>AppIcon</string>
</dict>
</plist>
PLIST

  cat > "$APP_BUNDLE/Contents/MacOS/launcher" <<EOF
#!/usr/bin/env bash
osascript -e 'tell application "Terminal"
  activate
  do script "cd \"$INSTALL_DIR\" && ./run.sh"
end tell'
EOF
  chmod +x "$APP_BUNDLE/Contents/MacOS/launcher"

  # Build native macOS AppIcon.icns from our 8-bit brain PNG using built-in sips + iconutil
  if [ -f "$INSTALL_DIR/static/app_icon.png" ] && command -v sips >/dev/null 2>&1 && command -v iconutil >/dev/null 2>&1; then
    ICONSET_DIR="$(mktemp -d)/AppIcon.iconset"
    mkdir -p "$ICONSET_DIR"
    for sz in 16 32 64 128 256 512; do
      sips -z "$sz" "$sz" "$INSTALL_DIR/static/app_icon.png" --out "$ICONSET_DIR/icon_${sz}x${sz}.png" >/dev/null 2>&1 || true
      sz2=$((sz * 2))
      sips -z "$sz2" "$sz2" "$INSTALL_DIR/static/app_icon.png" --out "$ICONSET_DIR/icon_${sz}x${sz}@2x.png" >/dev/null 2>&1 || true
    done
    iconutil -c icns "$ICONSET_DIR" -o "$APP_BUNDLE/Contents/Resources/AppIcon.icns" 2>/dev/null || true
    rm -rf "$(dirname "$ICONSET_DIR")"
  fi

  touch "$APP_BUNDLE"
  echo "✅ Created Spotlight-searchable macOS App: $APP_BUNDLE"
  echo "   (Press Cmd+Space and type 'Job Hunter AI' anytime to launch!)"

  # Also create a double-clickable fallback .command inside install folder (and Desktop if permitted)
  LOCAL_CMD="$INSTALL_DIR/Start Job Hunter AI.command"
  cat > "$LOCAL_CMD" <<EOF
#!/usr/bin/env bash
cd "$INSTALL_DIR"
./run.sh
EOF
  chmod +x "$LOCAL_CMD"

  DESKTOP_CMD="$HOME/Desktop/Job Hunter AI.command"
  if (cat > "$DESKTOP_CMD" <<EOF
#!/usr/bin/env bash
cd "$INSTALL_DIR"
./run.sh
EOF
  chmod +x "$DESKTOP_CMD") 2>/dev/null; then
    echo "✅ Also created Desktop shortcut: $DESKTOP_CMD"
  fi
elif [ "$OS_NAME" = "Linux" ]; then
  APP_DIR="$HOME/.local/share/applications"
  mkdir -p "$APP_DIR"
  cat > "$APP_DIR/job-hunter-ai.desktop" <<EOF
[Desktop Entry]
Name=Job Hunter AI
Comment=Local-First AI Job Search & Application Assistant
Exec=$INSTALL_DIR/run.sh
Path=$INSTALL_DIR
Icon=$INSTALL_DIR/static/app_icon.png
Terminal=true
Type=Application
Categories=Utility;Office;
EOF
  echo "✅ Created Linux desktop shortcut: $APP_DIR/job-hunter-ai.desktop"
fi

echo ""
echo "=============================================="
echo "   ✅ Job Hunter AI installed & ready!"
echo "=============================================="
echo "   Install folder : $INSTALL_DIR"
echo "   Launch anytime : Press Cmd+Space (Spotlight) and type 'Job Hunter AI'"
echo "                    or double-click 'Job Hunter AI' in Applications / Desktop"
echo "   Optional AI    : Install Ollama (https://ollama.com/download) for 100% free local AI,"
echo "                    or add an OpenRouter/Gemini/OpenAI/Anthropic key in Settings."
echo ""
echo "🚀 Launching Job Hunter AI now at http://127.0.0.1:8000 ..."
./run.sh
