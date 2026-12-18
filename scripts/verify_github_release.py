#!/usr/bin/env python3
"""Verify staged staff assets against the version and public key in the app."""

import argparse
import base64
import mmap
from pathlib import Path
import plistlib
import re
import xml.etree.ElementTree as ET

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey


SPARKLE = {"sparkle": "http://www.andymatuschak.org/xml-namespaces/sparkle"}
FEED_SIGNATURE = re.compile(
    rb"<!-- sparkle-signatures:\nedSignature: ([\w+/=]+)\nlength: (\d+)\n-->\s*\Z"
)


def verify(stage: Path, info_plist: Path, version: str, repository: str) -> None:
    releases_url = f"https://github.com/{repository}/releases"
    dmg = stage / f"Event.Control.Center.v{version}.dmg"
    with info_plist.open("rb") as stream:
        info = plistlib.load(stream)
    if (info["CFBundleVersion"], info["CFBundleShortVersionString"]) != (version, version):
        raise ValueError(f"The packaged app does not have version {version}.")
    if info["SUFeedURL"] != f"{releases_url}/latest/download/appcast.xml":
        raise ValueError("The packaged app points to the wrong Sparkle feed.")
    key = Ed25519PublicKey.from_public_bytes(base64.b64decode(info["SUPublicEDKey"], validate=True))

    feed = (stage / "appcast.xml").read_bytes()
    signature = FEED_SIGNATURE.search(feed)
    if signature is None or int(signature[2]) != signature.start():
        raise ValueError("The appcast is missing a valid Sparkle signature trailer.")
    key.verify(base64.b64decode(signature[1], validate=True), feed[:signature.start()])

    items = ET.fromstring(feed).findall("./channel/item")
    if len(items) != 1 or items[0].findtext("sparkle:version", namespaces=SPARKLE) != version:
        raise ValueError(f"The appcast must contain one item for version {version}.")
    item = items[0]
    if item.findtext("sparkle:shortVersionString", namespaces=SPARKLE) != version:
        raise ValueError(f"The appcast must display version {version}.")
    enclosure = item.find("enclosure")
    expected_url = f"{releases_url}/download/v{version}/{dmg.name}"
    if enclosure is None or enclosure.get("url") != expected_url:
        raise ValueError(f"The appcast download URL must be {expected_url}.")
    if enclosure.get("length") != str(dmg.stat().st_size):
        raise ValueError("The appcast download length does not match the DMG.")
    archive_signature = enclosure.attrib[f"{{{SPARKLE['sparkle']}}}edSignature"]
    with dmg.open("rb") as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
        key.verify(base64.b64decode(archive_signature, validate=True), data)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", type=Path)
    parser.add_argument("info_plist", type=Path)
    parser.add_argument("version")
    parser.add_argument("repository")
    args = parser.parse_args()
    try:
        verify(args.stage, args.info_plist, args.version, args.repository)
    except InvalidSignature:
        parser.exit(1, "The Sparkle appcast or DMG signature does not match the app's public key.\n")
    except (ValueError, OSError, KeyError, ET.ParseError) as error:
        parser.exit(1, f"Release asset verification failed: {error}\n")
    print("Verified the appcast version, download URL, and Sparkle signatures.")
