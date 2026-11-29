#!/usr/bin/env python3
"""Keep the NVIDIA modules a kernel recipe builds (_nvidia_modules=yes) at the NVIDIA userspace the
repositories ship: Arch extra's nvidia-utils for the open modules, [mainstream]'s nvidia-580xx-utils for
the 580xx ones. extra-testing is never followed, since a module package needing a version extra does not
have would hold every update back.

  nvidia_pins.py status <PKGBUILD>...             the pins, the shipped versions and the target (JSON)
  nvidia_pins.py update [--no-bump] <PKGBUILD>... move each recipe's pins to the shipped versions

update takes the sha256 NVIDIA publishes next to each new source file (<file>.sha256sum), checks the
download against it, writes the versions and checksums and bumps pkgrel, unless --no-bump (a kernel update
that already moves pkgrel). The 580xx kernel patches stay the recipe's files: they are compared with the
AUR's nvidia-580xx-utils at the commit [mainstream] was built from, read through the AUR's GitHub mirror,
and when the AUR changes them, update stops, to have them taken by hand. Arch's GitLab and the AUR web
answer automated reads with a bot check page, so neither is read.

Env: GITHUB_REPOSITORY ([mainstream]'s repository), NVIDIA_PINS_FIXTURES (a JSON file that answers every
network read instead, to test this script)."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

from repo_safety import descriptions

PINS = ("_nvidia_open_ver", "_nvidia_open_sha256", "_nvidia_580xx_ver", "_nvidia_580xx_sha256")
VERSION = re.compile(r"\d+(?:\.\d+)+")
EXTRA = "https://archlinux.org/packages/extra/x86_64/nvidia-utils/json/"
AUR_MIRROR = "https://github.com/archlinux/aur.git"
AUR_PACKAGE = "nvidia-580xx-utils"
REPO_DB = "https://github.com/{repository}/releases/download/mainstream-repo/mainstream.db"
OPEN_FILE = "NVIDIA-kernel-module-source-{ver}.tar.xz"
LEGACY_FILE = "NVIDIA-Linux-x86_64-{ver}.run"
OPEN_URL = "https://download.nvidia.com/XFree86/NVIDIA-kernel-module-source/" + OPEN_FILE
LEGACY_URL = "https://download.nvidia.com/XFree86/Linux-x86_64/{ver}/" + LEGACY_FILE
PATCH_PREFIX = "nvidia-580xx-"


class PinError(Exception):
    pass


def split_version(full, what):
    """580.196.07-1 -> ("580.196.07", "1"); an epoch is refused, the module recipe pins plain versions."""
    match = re.fullmatch(r"(\d+(?:\.\d+)+)-([1-9]\d*(?:\.\d+)?)", full or "")
    if not match:
        raise PinError(f"{what} has version {full!r}, not <pkgver>-<pkgrel>")
    return match[1], match[2]


def not_a_page(data, what):
    """data as text, refusing an HTML page (a bot check or an error page) where data was expected."""
    text = data.decode(errors="replace") if isinstance(data, bytes) else data
    head = text.lstrip()[:512].lower()
    if head.startswith(("<!doctype", "<html")) or "<head>" in head or "not a bot" in head:
        raise PinError(f"{what} came back as an HTML page (a bot check or an error page), not data")
    return text


def sha256sum_of(text, filename):
    """The sha256 in NVIDIA's <file>.sha256sum, which names that file."""
    match = re.fullmatch(r"([0-9a-f]{64}) [ *](\S+)\n?", text)
    if not match or match[2] != filename:
        raise PinError(f"NVIDIA's {filename}.sha256sum is not '<sha256>  {filename}': {text[:120]!r}")
    return match[1]


def parse_srcinfo(text):
    """The pkgbase section of a .SRCINFO, each key as a list of values."""
    fields = {}
    for line in text.splitlines():
        if line.startswith("pkgname = "):
            break
        key, sep, value = line.strip().partition(" = ")
        if sep:
            fields.setdefault(key, []).append(value)
    return fields


def checksum_of(fields, filename, algo):
    """The published checksum of the source whose file name is filename."""
    sources = fields.get("source", []) + fields.get("source_x86_64", [])
    sums = fields.get(f"{algo}sums", []) + fields.get(f"{algo}sums_x86_64", [])
    if len(sources) != len(sums):
        raise PinError(f"the published .SRCINFO lists {len(sources)} sources and {len(sums)} {algo}sums")
    found = [s for src, s in zip(sources, sums) if src.split("::")[-1].rsplit("/", 1)[-1] == filename]
    if len(found) != 1 or not re.fullmatch(r"[0-9a-f]+", found[0]):
        raise PinError(f"the published .SRCINFO has no single {algo} checksum for {filename}")
    return found[0]


class Network:
    """The real reads; Fixtures answers the same questions from a file."""

    def __init__(self, repository):
        self.repository = repository

    def read(self, url):
        with urllib.request.urlopen(url, timeout=120) as response:
            return response.read()

    def extra(self):
        data = json.loads(not_a_page(self.read(EXTRA), "extra's nvidia-utils JSON"))
        if data.get("epoch") not in (None, 0, "0"):
            raise PinError(f"extra's nvidia-utils has epoch {data['epoch']}")
        return f"{data['pkgver']}-{data['pkgrel']}"

    def mainstream(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "mainstream.db"
            path.write_bytes(self.read(REPO_DB.format(repository=self.repository)))
            for text in descriptions(path):
                lines = text.splitlines()
                fields = dict(zip(lines, lines[1:]))
                if fields.get("%NAME%") == "nvidia-580xx-utils":
                    return fields["%VERSION%"]
        raise PinError("[mainstream] has no nvidia-580xx-utils")

    def sha256sum(self, url):
        """The text of NVIDIA's <url>.sha256sum."""
        try:
            return not_a_page(self.read(url + ".sha256sum"), f"{url}.sha256sum")
        except urllib.error.HTTPError as error:
            raise PinError(f"NVIDIA publishes no {url}.sha256sum ({error.code})") from error

    def aur_builds(self):
        """(.SRCINFO text, {file: bytes}) of each AUR commit, newest first, read lazily."""
        with tempfile.TemporaryDirectory() as folder:
            # The mirror keeps one branch per package, with the package's whole AUR history.
            subprocess.run(["git", "clone", "-q", "--bare", "--single-branch", "--no-tags", "--branch",
                            AUR_PACKAGE, AUR_MIRROR, folder], check=True, timeout=600)
            commits = subprocess.run(["git", "-C", folder, "log", "--format=%H", "--", ".SRCINFO"],
                                     stdout=subprocess.PIPE, text=True, check=True).stdout.split()

            def show(commit, name):
                return subprocess.run(["git", "-C", folder, "show", f"{commit}:{name}"],
                                      stdout=subprocess.PIPE, check=True).stdout

            for commit in commits:
                yield show(commit, ".SRCINFO").decode(), lambda name, c=commit: show(c, name)

    def digest(self, url, algo):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "download"
            subprocess.run(["curl", "-fsSL", "--retry", "3", "--retry-delay", "5", "-o", str(path), url],
                           check=True, timeout=1800)
            with path.open("rb") as stream:
                return hashlib.file_digest(stream, algo).hexdigest()


class Fixtures(Network):
    def __init__(self, path):
        self.data = json.loads(Path(path).read_text())

    def extra(self):
        return self.data["extra"]

    def mainstream(self):
        return self.data["mainstream"]

    def sha256sum(self, url):
        if url not in self.data["sha256sum"]:
            raise PinError(f"NVIDIA publishes no {url}.sha256sum (404)")
        return not_a_page(self.data["sha256sum"][url], f"{url}.sha256sum")

    def aur_builds(self):
        for build in self.data["aur"]:
            yield build["srcinfo"], lambda name, b=build: b["files"][name].encode()

    def digest(self, url, algo):
        return self.data["downloads"][url][algo]


def sources():
    fixtures = os.environ.get("NVIDIA_PINS_FIXTURES")
    if fixtures:
        return Fixtures(fixtures)
    return Network(os.environ.get("GITHUB_REPOSITORY", "MainstreamOS/packages"))


def field(text, name):
    found = re.findall(rf"^{name}=(.*)$", text, re.M)
    if len(found) != 1:
        raise PinError(f"the recipe sets {name} {len(found)} times, not once")
    return found[0].strip("'\"")


def builds_modules(text):
    return re.search(r'^: "\$\{_nvidia_modules:=yes\}"$', text, re.M) is not None


def read_pins(text):
    pins = {name: field(text, name) for name in PINS}
    for name in ("_nvidia_open_ver", "_nvidia_580xx_ver"):
        if not VERSION.fullmatch(pins[name]):
            raise PinError(f"the recipe has {name}={pins[name]}, not a version")
    return pins


def shipped(src):
    """The userspace versions the repositories ship: {"open": (ver, rel), "580xx": (ver, rel)}."""
    return {"open": split_version(src.extra(), "extra's nvidia-utils"),
            "580xx": split_version(src.mainstream(), "[mainstream]'s nvidia-580xx-utils")}


def target(pins, wanted):
    """What moves, as {"open": ver, "580xx": ver} with only the families whose version differs."""
    moves = {}
    if pins["_nvidia_open_ver"] != wanted["open"][0]:
        moves["open"] = wanted["open"][0]
    if pins["_nvidia_580xx_ver"] != wanted["580xx"][0]:
        moves["580xx"] = wanted["580xx"][0]
    return moves


def label(wanted):
    """The run name's version: <open>+<580xx>."""
    return f"{wanted['open'][0]}+{wanted['580xx'][0]}"


def rewrite(text, values, bump):
    """The recipe with the pins in values set, and pkgrel raised by one when bump."""
    for name, value in values.items():
        text, count = re.subn(rf"(?m)^{name}=.*$", f"{name}={value}", text)
        if count != 1:
            raise PinError(f"the recipe sets {name} {count} times, not once")
    if bump:
        rel = field(text, "pkgrel")
        if not re.fullmatch(r"[1-9]\d*(?:\.\d+)?", rel):
            raise PinError(f"the recipe has pkgrel={rel}")
        text = re.sub(r"(?m)^pkgrel=.*$", f"pkgrel={int(rel.split('.')[0]) + 1}", text)
    return text


def published_open(src, ver):
    return sha256sum_of(src.sha256sum(OPEN_URL.format(ver=ver)), OPEN_FILE.format(ver=ver))


def published_legacy(src, ver, rel, recipe_dir):
    """NVIDIA's .run sha256 for the build [mainstream] has, after checking the AUR's patches are the recipe's.

    [mainstream] rebuilds of an AUR release (build-repo.sh's bump-pkgrel, 1 -> 1.1) match on the integer part."""
    sha = sha256sum_of(src.sha256sum(LEGACY_URL.format(ver=ver)), LEGACY_FILE.format(ver=ver))
    for text, read in src.aur_builds():
        fields = parse_srcinfo(not_a_page(text, f"the AUR's {AUR_PACKAGE} .SRCINFO"))
        if fields.get("pkgver") != [ver] or [r.split(".")[0] for r in fields.get("pkgrel", [])] != [rel.split(".")[0]]:
            continue
        if checksum_of(fields, LEGACY_FILE.format(ver=ver), "sha256") != sha:
            raise PinError(f"the AUR's {AUR_PACKAGE} {ver} lists another sha256 for {LEGACY_FILE.format(ver=ver)} "
                           f"than NVIDIA's {sha}")
        theirs = {}
        for source in fields.get("source", []):
            name = source.split("::")[-1].rsplit("/", 1)[-1]
            if name.endswith(".patch"):
                data = read(name)
                if hashlib.sha256(data).hexdigest() != checksum_of(fields, name, "sha256"):
                    raise PinError(f"the AUR's {name} does not match its own .SRCINFO")
                theirs[name] = hashlib.sha256(data).hexdigest()
        ours = {p.name.removeprefix(PATCH_PREFIX): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in Path(recipe_dir).glob(f"{PATCH_PREFIX}*.patch")}
        if theirs != ours:
            raise PinError(f"nvidia-580xx-utils {ver}-{rel} on the AUR has other kernel patches than the recipe "
                           f"({', '.join(sorted(theirs)) or 'none'}); take them into the recipe by hand")
        return sha
    raise PinError(f"no AUR commit of nvidia-580xx-utils builds {ver}-{rel}, the version [mainstream] has")


def recipe_sources(recipe_dir):
    out = subprocess.run(["makepkg", "--printsrcinfo"], cwd=recipe_dir, stdout=subprocess.PIPE,
                         text=True, check=True).stdout
    return parse_srcinfo(out).get("source", [])


def url_of(urls, filename):
    found = [u for u in urls if u.split("::")[-1].rsplit("/", 1)[-1] == filename]
    if len(found) != 1:
        raise PinError(f"the recipe does not download {filename} once")
    return found[0].split("::")[-1]


def update(paths, bump, src=None, log=print):
    """Move each modules recipe's pins; returns {path: {"open": ver, "580xx": ver}} of what moved."""
    src = src or sources()
    wanted = shipped(src)
    moved = {}
    checked = {}
    for path in map(Path, paths):
        text = path.read_text()
        if not builds_modules(text):
            continue
        pins = read_pins(text)
        moves = target(pins, wanted)
        if not moves:
            log(f"{path.parent.name}: NVIDIA modules already at {label(wanted)}")
            continue
        values = {}
        if "open" in moves:
            ver = wanted["open"][0]
            if "open" not in checked:
                checked["open"] = published_open(src, ver)
            values.update(_nvidia_open_ver=ver, _nvidia_open_sha256=checked["open"])
        if "580xx" in moves:
            ver, rel = wanted["580xx"]
            if "580xx" not in checked:
                checked["580xx"] = published_legacy(src, ver, rel, path.parent)
            values.update(_nvidia_580xx_ver=ver, _nvidia_580xx_sha256=checked["580xx"])
        new = rewrite(text, values, bump)
        path.write_text(new)
        try:
            # The recipe's own URLs, so what is checked is what makepkg downloads.
            urls = recipe_sources(path.parent)
            for family, pin, filename in (("open", "_nvidia_open_sha256", OPEN_FILE),
                                          ("580xx", "_nvidia_580xx_sha256", LEGACY_FILE)):
                if family not in moves:
                    continue
                url = url_of(urls, filename.format(ver=moves[family]))
                got = src.digest(url, "sha256")
                if got != values[pin]:
                    raise PinError(f"{url} has sha256 {got}, not the published {values[pin]}")
                log(f"{path.parent.name}: {url} matches NVIDIA's published sha256")
        except BaseException:
            path.write_text(text)
            raise
        moved[str(path)] = moves
        old = f"{pins['_nvidia_open_ver']}+{pins['_nvidia_580xx_ver']}"
        log(f"{path.parent.name}: NVIDIA modules {old} -> {label(wanted)}"
            + (f", pkgrel {field(text, 'pkgrel')} -> {field(new, 'pkgrel')}" if bump else ""))
    return moved


def status(paths, src=None):
    src = src or sources()
    wanted = shipped(src)
    recipes = {}
    for path in map(Path, paths):
        text = path.read_text()
        if builds_modules(text):
            pins = read_pins(text)
            recipes[path.parent.name] = {"pins": pins, "moves": target(pins, wanted)}
    pending = any(r["moves"] for r in recipes.values())
    return {"shipped": {k: "-".join(v) for k, v in wanted.items()}, "recipes": recipes,
            "target": label(wanted) if pending else None}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    show = commands.add_parser("status")
    show.add_argument("recipes", nargs="+")
    move = commands.add_parser("update")
    move.add_argument("--no-bump", action="store_true")
    move.add_argument("recipes", nargs="+")
    args = parser.parse_args()
    if args.command == "status":
        print(json.dumps(status(args.recipes), indent=2, sort_keys=True))
    else:
        update(args.recipes, not args.no_bump)


if __name__ == "__main__":
    try:
        main()
    except (PinError, OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        sys.exit(f"nvidia pins: {error}")
