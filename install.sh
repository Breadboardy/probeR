#!/usr/bin/env bash
# probeR installer -- sets up everything the PC side needs and drops a
# `probeR` command on your PATH so you can run it from anywhere.
#
# It does NOT touch the network if it doesn't have to: if your system
# Python already has pyserial, we just use that. No hanging on flaky wifi.
set -e

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN="$HOME/.local/bin"

echo ""
echo "  installing probeR ..."
echo ""

if ! command -v python3 >/dev/null 2>&1; then
  echo "  ! python3 not found:  sudo apt install python3"
  exit 1
fi

# --- work out which python to launch with ---
PYBIN=""

# 1. Best case: system python already has pyserial. No network, no venv.
if python3 -c "import serial" >/dev/null 2>&1; then
  PYBIN="$(command -v python3)"
  echo "  [ok] system python already has pyserial -- no download needed"

# 2. Otherwise try the offline-friendly apt package.
elif command -v apt-get >/dev/null 2>&1; then
  echo "  [i] pyserial missing. Installing the system package (needs sudo):"
  if sudo apt-get install -y python3-serial >/dev/null 2>&1 \
     && python3 -c "import serial" >/dev/null 2>&1; then
    PYBIN="$(command -v python3)"
    echo "  [ok] installed python3-serial"
  fi
fi

# 3. Last resort: a venv + pip (this is the part that needs the internet).
if [ -z "$PYBIN" ]; then
  echo "  [i] falling back to a pip install (needs internet, may be slow)..."
  python3 -m venv "$DIR/.venv"
  if "$DIR/.venv/bin/pip" install --timeout 20 --retries 1 pyserial >/dev/null 2>&1; then
    PYBIN="$DIR/.venv/bin/python"
    echo "  [ok] installed pyserial into a local venv"
  else
    echo ""
    echo "  ! couldn't get pyserial (no internet?). Install it any of these ways:"
    echo "        sudo apt install python3-serial"
    echo "        pip install pyserial"
    echo "  then re-run ./install.sh"
    rm -rf "$DIR/.venv"
    exit 1
  fi
fi

# --- launcher on PATH ---
mkdir -p "$BIN"
cat > "$BIN/probeR" <<EOF
#!/usr/bin/env bash
exec "$PYBIN" "$DIR/prober.py" "\$@"
EOF
chmod +x "$BIN/probeR"
echo "  [ok] 'probeR' command installed to $BIN"

# --- helpful hints (non-fatal) ---
if id -nG "$USER" 2>/dev/null | grep -qvw dialout; then
  echo "  [i] for USB serial without sudo, run once then log out/in:"
  echo "        sudo usermod -aG dialout $USER"
fi
case ":$PATH:" in
  *":$BIN:"*) ;;
  *) echo "  [i] add this to ~/.bashrc so 'probeR' is found:"
     echo "        export PATH=\"\$HOME/.local/bin:\$PATH\"" ;;
esac

echo ""
echo "  done. Try it with no hardware:   probeR scan --demo"
echo ""
