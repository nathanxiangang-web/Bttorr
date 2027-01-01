"""Prepare one independent qBittorrent development profile. No global writes."""

import base64
import hashlib
import json
import os
from pathlib import Path
import secrets
import sys
import urllib.request

ROOT = Path(__file__).resolve().parent
R = ROOT / 'runtime'
CONFIG = R / 'profile/qBittorrent/config/qBittorrent.conf'
SECRET = R / 'access.json'
BINARY = R / 'qbittorrent-nox'
URL = (
    'https://github.com/userdocs/qbittorrent-nox-static/releases/download/'
    'release-5.3.2_v2.1.3/x86_64-qbittorrent-nox'
)
SHA = 'e35bfa325f6a1fe7257b0b89208df31e523b87f46191df814f0a6f7bb5979513'


def init():
    os.umask(0o077)
    for folder in [R, ROOT / 'library', ROOT / 'inbox', R / 'downloads', CONFIG.parent]:
        folder.mkdir(parents=True, exist_ok=True)
    if not BINARY.exists():
        with urllib.request.urlopen(URL, timeout=90) as response:
            data = response.read(80000000)
        if hashlib.sha256(data).hexdigest() != SHA:
            sys.exit("Unexpected binary checksum")
        BINARY.write_bytes(data)
        BINARY.chmod(0o700)
    if hashlib.sha256(BINARY.read_bytes()).hexdigest() != SHA:
        sys.exit("Unexpected local binary checksum")
    if not SECRET.exists():
        if CONFIG.exists():
            sys.exit("Existing profile without secrets. Refusing to reset it.")
        SECRET.write_text(
            json.dumps(
                dict(username='admin', password=secrets.token_urlsafe(24), bridge=secrets.token_hex(32))
            )
        )
    if CONFIG.exists():
        return
    info = json.loads(SECRET.read_text())
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac('sha512', info['password'].encode(), salt, 100000, 64)
    encoded = ':'.join(base64.b64encode(s).decode() for s in (salt, digest))
    CONFIG.write_text(
        fr"""[Preferences]
WebUI\Address=127.0.0.1
WebUI\Port=18932
WebUI\Username=admin
WebUI\Password_PBKDF2="@ByteArray({encoded})"
WebUI\LocalHostAuth=true
WebUI\CSRFProtection=true
WebUI\HostHeaderValidation=true

[BitTorrent]
Session\DefaultSavePath={R / 'downloads'}
Session\DHTEnabled=false
Session\PeXEnabled=false
Session\LSDEnabled=false
Session\Interface=lo
Session\InterfaceName=lo
Session\InterfaceAddress=127.0.0.1
Session\Port=18934
Session\SSRFMitigation=true
Session\QueueingSystemEnabled=false

[Network]
PortForwardingEnabled=false
"""
    )


if __name__ == '__main__':
    init()
