"""Exit 0 when VERSION is at least as new as every stable tag given, else 1.

release.yml moves the major tag (v0) only when this passes, so a maintenance
release cut from an older stable (0.63.1 after 0.64.0) never moves it back.
Pre-release tags (b, rc, ...) are ignored.

    python .github/scripts/newest_stable.py 0.63.1 v0.62.0 v0.63.0 v0.64.0b1
"""
import sys

from packaging.version import InvalidVersion, Version


def is_newest(version, tags):
    mine = Version(version)
    for tag in tags:
        try:
            other = Version(tag.removeprefix("v"))
        except InvalidVersion:
            continue
        if not other.is_prerelease and other > mine:
            return False
    return True


if __name__ == "__main__":
    sys.exit(0 if is_newest(sys.argv[1], sys.argv[2:]) else 1)
