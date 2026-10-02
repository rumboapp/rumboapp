#!/bin/bash
# Doble clic para abrir la app (ver LEEME.txt).
cd "$(dirname "$0")"
PY=""
for c in /usr/local/bin/python3 /Library/Frameworks/Python.framework/Versions/Current/bin/python3 /opt/homebrew/bin/python3; do
  if [ -x "$c" ]; then PY="$c"; break; fi
done
if [ -z "$PY" ] && command -v python3 >/dev/null 2>&1; then PY="python3"; fi
if [ -z "$PY" ]; then
  echo ""
  echo "  Falta instalar Python 3 (ver LEEME.txt, paso 1)."
  echo "  Descárgalo de https://www.python.org/downloads/ mientras tengas internet."
  echo ""
  read -n 1 -s -r -p "  Presiona una tecla para cerrar…"
  exit 1
fi
"$PY" app.py
