#!/bin/sh
# Builds WestTV.apk (the Fire TV / Android TV wrapper) with the Android SDK tools alone, no Gradle.
# Run from Git Bash:  sh firetv/build.sh
set -e
cd "$(dirname "$0")"
SDK="${ANDROID_SDK_ROOT:-$LOCALAPPDATA/Android/Sdk}"
BT="$SDK/build-tools/34.0.0"
JAR="$SDK/platforms/android-34/android.jar"
export JAVA_HOME="${JAVA_HOME:-/c/Program Files/Eclipse Adoptium/jdk-21.0.5.11-hotspot}"
export PATH="$JAVA_HOME/bin:$PATH"
rm -rf build && mkdir -p build/classes build/dex
"$BT/aapt2" compile --dir res -o build/res.zip
"$BT/aapt2" link -o build/base.apk -I "$JAR" --manifest AndroidManifest.xml build/res.zip
# libs/: androidx.webkit (its classes.jar, Java 8 bytecode), for the script the app puts into the player frames.
LIBS=$(ls libs/*.jar | tr '\n' ';')
javac -nowarn --release 8 -Xlint:-options -cp "$JAR;$LIBS" -d build/classes $(find src -name '*.java')
# d8 through java, not d8.bat, and on our class files, not a jar: this d8 fails on jars made by a recent JDK
# (the libs/ jars are Java 8 bytecode, which it takes).
java -cp "$BT/lib/d8.jar" com.android.tools.r8.D8 --release --min-api 22 --lib "$JAR" --output build/dex $(find build/classes -name "*.class") libs/*.jar
(cd build/dex && "$BT/aapt" add ../base.apk classes.dex >/dev/null)
"$BT/zipalign" -f 4 build/base.apk build/aligned.apk
# The signing key and its password live in the WestViewer data folder (or WESTTV_KEYSTORE / WESTTV_KS_PASS_FILE),
# never in the repository. An update must be signed with the same key to install over the old app, so keep them.
# An older checkout's firetv/sign.keystore is still used (and copied to the data folder) if that is where the key is.
PASS="${WESTTV_KS_PASS_FILE:-$LOCALAPPDATA/WestViewer/firetv-sign.pass}"
KS="${WESTTV_KEYSTORE:-$LOCALAPPDATA/WestViewer/firetv-sign.keystore}"
# Only this account may read the key and its password (no access inherited from the folder). Run on every build,
# so a file made by an older build.sh is fixed too; a build stops if that fails.
owner_only() {
    if command -v icacls >/dev/null 2>&1; then
        MSYS2_ARG_CONV_EXCL='*' icacls "$(cygpath -w "$1")" /inheritance:r /grant:r "${USERNAME:?}:F" >/dev/null \
            || { echo "could not restrict $1 to this account" >&2; exit 1; }
    else
        chmod 600 "$1" || exit 1
    fi
}
if [ ! -f "$KS" ] && [ -f sign.keystore ]; then
    mkdir -p "$(dirname "$KS")" && cp sign.keystore "$KS" || KS=sign.keystore
fi
if [ ! -f "$KS" ]; then
    mkdir -p "$(dirname "$KS")"
    if [ ! -f "$PASS" ]; then
        : > "$PASS" && owner_only "$PASS"   # restricted before the password goes in
        head -c 18 /dev/urandom | base64 | tr -d '\n' > "$PASS"
    fi
    keytool -genkeypair -keystore "$KS" -storetype PKCS12 -storepass:file "$PASS" -alias westtv \
        -keyalg RSA -keysize 2048 -validity 20000 -dname "CN=WestViewer TV"
fi
[ -f "$PASS" ] || { echo "No signing password in $PASS" >&2; exit 1; }
owner_only "$PASS"
owner_only "$KS"
"$BT/apksigner.bat" sign --ks "$KS" --ks-pass "file:$PASS" --out WestTV.apk build/aligned.apk
"$BT/apksigner.bat" verify WestTV.apk && ls -la WestTV.apk
