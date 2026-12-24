"""Build the dependency-free Android APK using Android SDK command-line tools."""

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile

G_PROJECT = Path(__file__).resolve().parent
G_ANDROID_NS = "http://schemas.android.com/apk/res/android"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--sdk",
        type=Path,
        default=os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT"),
    )
    parser.add_argument("--build-tools", default="36.1.0")
    parser.add_argument("--java-home", type=Path, default=os.environ.get("JAVA_HOME"))
    parser.add_argument(
        "--keystore",
        type=Path,
        help="Release signing keystore; password from ANDROID_KEYSTORE_PASSWORD",
    )
    parser.add_argument("--alias", default="androiddebugkey")
    args = parser.parse_args()
    sdk = args.sdk
    if sdk is None:
        sdk = Path.home() / (
            "Library/Android/sdk" if sys.platform == "darwin" else "Android/Sdk"
        )
    java_home = args.java_home
    if java_home is None and sys.platform == "darwin":
        bundled = Path("/Applications/Android Studio.app/Contents/jbr/Contents/Home")
        if bundled.is_dir():
            java_home = bundled
    environment = dict(os.environ)
    if java_home is not None:
        environment["JAVA_HOME"] = str(java_home)
        environment["PATH"] = str(java_home / "bin") + os.pathsep + environment["PATH"]
    tools = sdk / "build-tools" / args.build_tools
    android_jar = sdk / "platforms/android-36/android.jar"
    if not android_jar.is_file() or not tools.is_dir():
        parser.error(
            "Install platforms;android-36 and build-tools;"
            + args.build_tools
            + " in the selected SDK"
        )

    def run(*command):
        subprocess.run([str(part) for part in command], check=True, env=environment)

    build = G_PROJECT / "build"
    for name in ("classes", "dex", "generated"):
        path = build / name
        if path.exists():
            shutil.rmtree(path)
        path.mkdir(parents=True)
    manifest = ET.parse(G_PROJECT / "src/main/AndroidManifest.xml")
    ET.register_namespace("android", G_ANDROID_NS)
    manifest.find("application").set(
        f"{{{G_ANDROID_NS}}}debuggable", "true" if args.keystore is None else "false"
    )
    manifest_path = build / "AndroidManifest.xml"
    manifest.write(manifest_path, encoding="utf-8", xml_declaration=True)
    resources = build / "resources.zip"
    run(
        tools / "aapt2", "compile", "--dir", G_PROJECT / "src/main/res", "-o", resources
    )
    unsigned = build / "unsigned.apk"
    run(
        tools / "aapt2",
        "link",
        "--manifest",
        manifest_path,
        "-I",
        android_jar,
        "--java",
        build / "generated",
        "-o",
        unsigned,
        resources,
    )
    run(
        "javac",
        "--release",
        "8",
        "-encoding",
        "UTF-8",
        "-classpath",
        android_jar,
        "-d",
        build / "classes",
        *sorted((build / "generated").rglob("*.java")),
        *sorted((G_PROJECT / "src/main/java").rglob("*.java")),
    )
    run(
        tools / "d8",
        "--min-api",
        "26",
        "--lib",
        android_jar,
        "--output",
        build / "dex",
        *sorted((build / "classes").rglob("*.class")),
    )
    with zipfile.ZipFile(unsigned, "a", compression=zipfile.ZIP_DEFLATED) as apk:
        for dex in sorted((build / "dex").glob("*.dex")):
            apk.write(dex, dex.name)
    aligned = build / "aligned.apk"
    run(tools / "zipalign", "-f", "4", unsigned, aligned)
    keystore = args.keystore or Path.home() / ".android/debug.keystore"
    if args.keystore is None and not keystore.exists():
        keystore.parent.mkdir(parents=True, exist_ok=True)
        run(
            "keytool",
            "-genkeypair",
            "-keystore",
            keystore,
            "-storepass",
            "android",
            "-keypass",
            "android",
            "-alias",
            "androiddebugkey",
            "-keyalg",
            "RSA",
            "-keysize",
            "2048",
            "-validity",
            "10000",
            "-dname",
            "CN=Android Debug,O=Android,C=US",
        )
        keystore.chmod(0o600)
    if args.keystore is None:
        environment["ANDROID_KEYSTORE_PASSWORD"] = "android"
    elif not environment.get("ANDROID_KEYSTORE_PASSWORD"):
        parser.error("Set ANDROID_KEYSTORE_PASSWORD for release signing")
    output = build / (
        "pizero-android-bridge-debug.apk"
        if args.keystore is None
        else "pizero-android-bridge.apk"
    )
    run(
        tools / "apksigner",
        "sign",
        "--ks",
        keystore,
        "--ks-key-alias",
        args.alias,
        "--ks-pass",
        "env:ANDROID_KEYSTORE_PASSWORD",
        "--out",
        output,
        aligned,
    )
    run(tools / "apksigner", "verify", "--verbose", output)
    print(output)


if __name__ == "__main__":
    main()
