"""Check source consistency on pushes and the ARM64 image before a release."""
import argparse
import hashlib
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]


def require(ok, message):
    if not ok:
        raise SystemExit(message)


def check(tag='', image_version='', platform=''):
    metadata = (ROOT / 'pyproject.toml').read_text()
    versions = re.findall(r'^version\s*=\s*"([0-9.]+(?:dev\d+)?)"$', metadata, re.M)
    require(len(versions) == 1, 'Expected one project version')
    version = versions[0]
    package = (ROOT / 'avionmesh_pi/__init__.py').read_text()
    require(re.findall(r'^__version__\s*=\s*"([^"]+)"', package, re.M) == [version],
            'Package and project versions disagree')
    readme = ROOT / ('publication/README.md' if (ROOT / 'publication').is_dir() else 'README.md')
    advertised = re.findall(r'Development build:? ([0-9]+\.[0-9]+\.[0-9]+(?:\.dev\d+)?)', readme.read_text())
    require(len(advertised) >= 2 and set(advertised) == {version}, 'Update the README badge and version')
    if tag:
        require(tag == 'v' + version.replace('.dev', '-dev'), 'Release tag and source version disagree')
    if image_version or platform:
        require(image_version == version and platform == 'linux/arm64', 'Check the Pi image version and platform')
    manifest = ROOT / 'SOURCE-MANIFEST.json'
    if tag and manifest.exists():
        for name, digest in json.loads(manifest.read_text())['files'].items():
            path = ROOT / name
            require(path.resolve().is_relative_to(ROOT) and path.is_file()
                    and hashlib.sha256(path.read_bytes()).hexdigest() == digest,
                    'Source manifest mismatch for ' + name)
    print('Version checks passed for ' + version)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tag', default='')
    parser.add_argument('--image-version', default='')
    parser.add_argument('--platform', default='')
    check(**vars(parser.parse_args()))
