#!/usr/bin/env python3
"""Bump the Stackroom version everywhere and roll the CHANGELOG, in one step.

    python tools/bump_version.py 1.3.1

Does this:
  * sets VERSION in docker/app/web.py and windows/app/web.py, and the README badge
  * turns the current "## [Unreleased]" notes in CHANGELOG.md into a new
    "## [1.3.1] - <today>" section (leaving an empty Unreleased above it)
    and updates the compare/release links at the bottom

Then commit and push to main. The Release workflow
(.github/workflows/release.yml) builds and publishes the release.
"""
import datetime
import pathlib
import re
import sys

root = pathlib.Path(__file__).resolve().parent.parent
if len(sys.argv) != 2 or not re.fullmatch(r"\d+\.\d+\.\d+", sys.argv[1]):
    sys.exit("usage: python tools/bump_version.py X.Y.Z")
new = sys.argv[1]

# Every place that holds the version (the CI and Release workflows compare the same three).
PLACES = (
    ("docker/app/web.py", r'^VERSION = "([^"]+)"', 'VERSION = "{}"'),
    ("windows/app/web.py", r'^VERSION = "([^"]+)"', 'VERSION = "{}"'),
    ("README.md", r"badge/version-([0-9.]+)-", "badge/version-{}-"),
)

# Look at everything first, so a problem never leaves half the files changed
changed = {}
for path, pattern, text in PLACES:
    s = (root / path).read_text(encoding="utf-8")
    s2, n = re.subn(pattern, text.format(new), s, flags=re.M)
    if n != 1:
        sys.exit(f"could not find the version line in {path} - nothing was changed")
    changed[path] = s2

text = (root / "CHANGELOG.md").read_text(encoding="utf-8")
if f"## [{new}]" in text:
    log = f"CHANGELOG.md already has a [{new}] section - left alone"
else:
    m = re.search(r"^## \[Unreleased\][^\n]*\n(.*?)(?=^## \[|^\[[^\]]+\]: |\Z)", text, flags=re.S | re.M)
    if not m or not m.group(1).strip():
        log = ("WARNING: '## [Unreleased]' in CHANGELOG.md is empty - add release notes "
               f"under it, then add a '## [{new}] - date' heading above them (the release "
               "will fail without notes for this version).")
    else:
        today = datetime.date.today().isoformat()
        text = text.replace("## [Unreleased]", f"## [Unreleased]\n\n## [{new}] - {today}", 1)
        prev = re.search(r"^\[Unreleased\]: (\S+)/compare/v([\d.]+)\.\.\.HEAD", text, flags=re.M)
        if prev:
            base, old = prev.group(1), prev.group(2)
            text = re.sub(r"^\[Unreleased\]: .*$",
                          f"[Unreleased]: {base}/compare/v{new}...HEAD\n"
                          f"[{new}]: {base}/compare/v{old}...v{new}",
                          text, count=1, flags=re.M)
        changed["CHANGELOG.md"] = text
        log = f"CHANGELOG.md: Unreleased notes moved to [{new}] - {today}"

for path, s in changed.items():
    (root / path).write_bytes(s.encode("utf-8"))
    if path != "CHANGELOG.md":
        print("updated", path)
print(log)
print(f"\nNext: review the changes, commit, and push to main (GitHub Desktop) - "
      f"release v{new} is built automatically.")
