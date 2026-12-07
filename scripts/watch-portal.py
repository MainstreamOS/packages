#!/usr/bin/env python3
"""Report once, in an issue, when Arch's Hyprland portal has the logout fix our build carries."""

import json
import os
import subprocess

import repo_safety
from repo_safety import create_issue, fetch, marked_issues

UPSTREAM = "hyprwm/xdg-desktop-portal-hyprland"
# Backported by pkgbuilds/xdg-desktop-portal-hyprland; without it the portal crashes at logout.
FIX = "705ae6e6190a89e6e7687e572b88a9399660b2e8"
MARK = "<!-- portal-watch -->"


def watch(repository):
    arch = json.loads(fetch("https://archlinux.org/packages/extra/x86_64/xdg-desktop-portal-hyprland/json/"))
    version, release = arch["pkgver"], f"{arch['pkgver']}-{arch['pkgrel']}"
    # Arch builds the upstream release tarball for pkgver, so the fix is in its build
    # exactly when that release tag contains the commit.
    try:
        status = json.loads(repo_safety.gh("api", f"repos/{UPSTREAM}/compare/{FIX}...v{version}"))["status"]
    except subprocess.CalledProcessError:
        print(f"::error::Arch ships {release}, and upstream has no v{version} tag to compare.")
        raise SystemExit(1)
    if status not in ("ahead", "identical"):
        print(f"Arch ships {release}; v{version} does not contain {FIX[:7]} yet.")
        return
    # Closed ones count too, so closing the issue settles it.
    if marked_issues(repository, MARK):
        print(f"Already filed: Arch's {release} has the logout fix.")
        return
    title = f"Arch's xdg-desktop-portal-hyprland {release} has the logout fix: switch to it"
    body = [
        f"Arch's [extra] ships xdg-desktop-portal-hyprland {release}, built from upstream v{version}, which contains "
        f"{FIX[:7]}: the fix for the crash at logout that `pkgbuilds/xdg-desktop-portal-hyprland` backports. "
        "That patch was the last reason to build our own portal.",
        "",
        "Until ours is gone, it hides Arch's newer portal releases, since pacman takes a package from the first "
        "repository that has it.",
        "",
        "### To do",
        "- [ ] First ship a one-time switch in dots-hyprland's update helper: when the installed portal is not Arch's "
        "and [mainstream] no longer has it, add `extra/xdg-desktop-portal-hyprland` to the upgrade. pacman keeps a "
        "build with the same or a higher version otherwise. Delete a cached [mainstream] package whose file name "
        "matches Arch's beforehand, or pacman rejects Arch's signature on it and aborts the whole update.",
        "- [ ] Then remove `xdg-desktop-portal-hyprland::local` from `packages.list` and "
        "`pkgbuilds/xdg-desktop-portal-hyprland/`.",
        "- [ ] Remove `.github/workflows/portal-watch.yml` and `scripts/watch-portal.py`.",
        "",
        MARK,
    ]
    create_issue(repository, title, "\n".join(body), MARK)
    print(f"Opened: {title}")


if __name__ == "__main__":
    watch(os.environ.get("GITHUB_REPOSITORY", "MainstreamOS/packages"))
