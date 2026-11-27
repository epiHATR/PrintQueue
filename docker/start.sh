#!/bin/sh
set -eu

mkdir -p /data/uploads /data/tmp /run/cups /var/log/supervisor /var/cache/cups /var/spool/cups
chmod 750 /data /data/uploads /data/tmp || true
chmod 755 /run/cups /var/cache/cups /var/spool/cups 2>/dev/null || true

PRINTER_NAME="${PRINTER_NAME:-Brother_MFC_L2710DW}"
PRINTER_HOST="${PRINTER_HOST:-192.168.3.191}"
PRINTER_PORT="${PRINTER_PORT:-9100}"
PRINTER_MODEL="${PRINTER_MODEL:-auto}"

# Start CUPS temporarily to configure the printer queue
# It will be stopped before supervisord takes over
/usr/sbin/cupsd -l >/var/log/cups/startup.log 2>&1 &
CUPS_PID=$!
echo "Started temporary CUPS daemon with PID $CUPS_PID"

# Wait for cupsd to be ready
i=0
until lpstat -r >/dev/null 2>&1; do
  i=$((i+1))
  [ "$i" -lt 20 ] || { echo "ERROR: CUPS failed to start"; exit 1; }
  sleep 1
done
echo "CUPS is ready, waiting for full initialization..."
sleep 3  # Extra time for CUPS to fully initialize

echo "Configuring printer queue..."

URI="socket://${PRINTER_HOST}:${PRINTER_PORT}"

if [ "$PRINTER_MODEL" = "auto" ] || [ -z "$PRINTER_MODEL" ]; then
  MODEL="$(lpinfo -m 2>/dev/null | grep -i 'MFC-L2710DW' | head -n 1 | awk '{print $1}')"
  if [ -z "$MODEL" ]; then
    MODEL="$(lpinfo -m 2>/dev/null | grep -i 'brlaser' | head -n 1 | awk '{print $1}')"
  fi
else
  MODEL="$PRINTER_MODEL"
fi

if [ -n "$MODEL" ]; then
  echo "Adding printer with model: $MODEL"
  lpadmin -p "$PRINTER_NAME" -E -v "$URI" -m "$MODEL" && echo "✓ Printer added successfully" || echo "✗ Failed to add printer"
  lpadmin -p "$PRINTER_NAME" -o printer-is-shared=false && echo "✓ Sharing disabled" || echo "✗ Failed to disable sharing"
else
  echo "WARNING: No brlaser model found. Installing a raw queue as a fallback."
  echo "Raw queues may not convert PDF/Office documents or honor print options."
  lpadmin -p "$PRINTER_NAME" -E -v "$URI" -m raw && echo "✓ Raw queue added" || echo "✗ Failed to add raw queue"
fi

cupsenable "$PRINTER_NAME" && echo "✓ Printer enabled" || echo "✗ Failed to enable printer"
cupsaccept "$PRINTER_NAME" && echo "✓ Printer accepting jobs" || echo "✗ Failed to accept jobs"

# Verify configuration
echo "Final printer status:"
lpstat -p -d

echo "Printer queue configured. Stopping temporary CUPS daemon..."
kill $CUPS_PID 2>/dev/null || true
sleep 2

echo "Starting supervisord (which will manage CUPS and API)..."
exec /usr/bin/supervisord -n
