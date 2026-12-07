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
# The signing key stays beside the project: an update must be signed with the same key to install over the old app.
# Its password is not: it lives in the WestViewer data folder (or WESTTV_KS_PASS_FILE), so the project folder alone
# cannot sign an app that installs over this one.
PASS="${WESTTV_KS_PASS_FILE:-$LOCALAPPDATA/WestViewer/firetv-sign.pass}"
if [ ! -f sign.keystore ]; then
    [ -f "$PASS" ] || head -c 18 /dev/urandom | base64 | tr -d '\n' > "$PASS"
    keytool -genkeypair -keystore sign.keystore -storetype PKCS12 -storepass:file "$PASS" -alias westtv \
        -keyalg RSA -keysize 2048 -validity 20000 -dname "CN=WestViewer TV"
fi
[ -f "$PASS" ] || { echo "No signing password in $PASS" >&2; exit 1; }
"$BT/apksigner.bat" sign --ks sign.keystore --ks-pass "file:$PASS" --out WestTV.apk build/aligned.apk
"$BT/apksigner.bat" verify WestTV.apk && ls -la WestTV.apk
