#!/bin/bash
set -euo pipefail
version=$(python -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])')
arch=$(uname -m)
app=dist/SoundExplorer.app
bin="$app/Contents/MacOS"
pkg="dist/SoundExplorer-$version-macOS-$arch.pkg"
mkdir -p build/AppIcon.iconset
sips -s format png icon.ico --out build/icon.png >/dev/null
for n in 16 32 128 256 512; do
    sips -z "$n" "$n" build/icon.png --out "build/AppIcon.iconset/icon_${n}x$n.png" >/dev/null
    sips -z "$((n*2))" "$((n*2))" build/icon.png --out "build/AppIcon.iconset/icon_${n}x$n@2x.png" >/dev/null
done
iconutil --convert icns build/AppIcon.iconset
python -m PyInstaller --noconfirm --log-level WARN macos/SoundExplorer.spec
# The shared desktop registration and worker code locates these two names.
ln -s SoundExplorer "$bin/SoundExplorer.exe"
cat >"$bin/SoundExplorer.MCP.exe" <<'SH'
#!/bin/sh
exec "$(/usr/bin/dirname "$0")/SoundExplorer" --mac-stdio "$@"
SH
chmod 755 "$bin/SoundExplorer.MCP.exe"
ln -s SoundExplorer.MCP.exe "$bin/SoundExplorer.MCP"
codesign --force --deep --sign - --timestamp=none "$app"
codesign --verify --deep --strict --verbose=2 "$app"
# Do not let Installer update a build tree, a Downloads copy or a moved app.
stage=$(mktemp -d build/installer.XXXXXXXX)
ditto "$app" "$stage/SoundExplorer.app"
pkgbuild --root "$stage" --install-location /Applications --component-plist macos/components.plist \
    --version "$version" \
    --identifier io.github.meidios.SoundExplorer.pkg --ownership recommended "$pkg"
shasum -a 256 "$pkg"
