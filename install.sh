#!/bin/sh
# Adds Meridian to your app menu (current user only). Undo with: ./install.sh --remove
set -e
here=$(dirname "$(readlink -f "$0")")
data="${XDG_DATA_HOME:-$HOME/.local/share}"
desktop="$data/applications/app.meridian.Browser.desktop"
icon="$data/icons/hicolor/scalable/apps/app.meridian.Browser.svg"
if [ "$1" = "--remove" ]; then
  rm -f "$desktop" "$icon"
  echo "Removed the menu entry. Browsing data stays in $data/meridian"
  exit 0
fi
mkdir -p "$(dirname "$desktop")" "$(dirname "$icon")"
cp "$here/data/app.meridian.Browser.svg" "$icon"
cat > "$desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Meridian
GenericName=Web Browser
Comment=Browse the web with WebKit
Exec="$here/meridian-browser" %U
Icon=app.meridian.Browser
Categories=Network;WebBrowser;
MimeType=text/html;x-scheme-handler/http;x-scheme-handler/https;
StartupNotify=true
Actions=private;

[Desktop Action private]
Name=New Private Window
Exec="$here/meridian-browser" --private
EOF
echo "Installed. Look for Meridian in your app menu."
