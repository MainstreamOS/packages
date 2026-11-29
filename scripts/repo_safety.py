#!/usr/bin/env python3
"""Version rebuilds and publish pacman repositories without replacing packages."""

import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime


TAG = "mainstream-repo"
LEDGER = "retained-packages.json"
MUTABLE = {"mainstream.db", "mainstream.db.sig", "mainstream.files", "mainstream.files.sig", LEDGER}
RETENTION = 30 * 24 * 60 * 60
ASSET_LIMIT = 1000
PACKAGE = re.compile(r"[A-Za-z0-9@_+.-]+\.pkg\.tar\.zst(?:\.sig)?\Z")


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def sha256(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_json(path):
    return json.loads(Path(path).read_text())


def write_json(path, value):
    Path(path).write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def fetch(url, headers=None, timeout=60):
    """The body at url. A dropped connection, a timeout or an answer of 429 or 5xx is tried twice more,
    30 and then 60 seconds later; any other HTTP error is raised at once."""
    request = urllib.request.Request(url, headers=headers or {})
    for wait in (30, 60, None):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            if wait is None or (error.code < 500 and error.code != 429):
                raise
            error.close()
            problem = f"HTTP {error.code}"
        except OSError as error:
            if wait is None:
                raise
            problem = str(error)
        except http.client.HTTPException as error:
            # A body cut short is not an OSError; callers catch network failures as one.
            if wait is None:
                raise urllib.error.URLError(error) from error
            problem = repr(error)
        print(f"{url}: {problem}; trying again in {wait} s", file=sys.stderr, flush=True)
        time.sleep(wait)


def gh(*args, again=True):
    """gh's output. A failure other than an HTTP 4xx answer (429 aside) is tried twice more, 30 and then
    60 seconds later; again=False is for a call that must not run twice."""
    for wait in (30, 60, None):
        result = subprocess.run(["gh", *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        sys.stderr.write(result.stderr)
        if result.returncode == 0:
            return result.stdout
        if wait is None or not again or re.search(r"\bHTTP 4(?!29)\d\d\b", result.stderr):
            raise subprocess.CalledProcessError(result.returncode, result.args, result.stdout, result.stderr)
        print(f"gh {' '.join(args[:2])}: trying again in {wait} s", file=sys.stderr, flush=True)
        time.sleep(wait)


def marked_issues(repository, mark, state="all"):
    """The repository's issues whose body carries mark, in gh's order."""
    issues = json.loads(gh("issue", "list", "--repo", repository, "--state", state, "--limit", "1000",
                           "--json", "number,state,body"))
    return [issue for issue in issues if mark in (issue.get("body") or "")]


def create_issue(repository, title, body, mark):
    """Open an issue whose body carries mark. GitHub can answer with an error after making the issue, so a
    failed try looks for an open issue with the mark before making it again."""
    args = ("issue", "create", "--repo", repository, "--title", title, "--body", body)
    try:
        gh(*args, again=False)
    except subprocess.CalledProcessError:
        time.sleep(30)
        if not marked_issues(repository, mark, "open"):
            gh(*args, again=False)


def stamp(text):
    """A time as GitHub or archlinux.org writes it."""
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def descriptions(path):
    """The text of each package description in a repository database, without extracting any archive paths."""
    with tarfile.open(path, "r:*") as archive:
        for member in archive:
            if not member.isfile() or not member.name.endswith("/desc"):
                continue
            if member.size > 4 * 1024 * 1024:
                raise ValueError("oversized repository description")
            yield archive.extractfile(member).read().decode()


def database(path):
    """Read package references without extracting any archive paths."""
    packages = {}
    for text in descriptions(path):
        lines = text.splitlines()
        fields = dict(zip(lines, lines[1:]))
        name = fields["%FILENAME%"]
        if not PACKAGE.fullmatch(name) or name.endswith(".sig"):
            raise ValueError(f"unsafe package filename: {name}")
        digest = fields["%SHA256SUM%"]
        if not re.fullmatch(r"[0-9a-f]{64}", digest) or name in packages:
            raise ValueError(f"invalid or duplicate database entry: {name}")
        packages[name] = {"sha256": digest, "size": int(fields["%CSIZE%"])}
        if "%BASE%" in fields:
            packages[name]["base"] = fields["%BASE%"]
    if not packages:
        raise ValueError("empty repository database")
    return packages


class GitHub:
    def __init__(self, repository):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
            raise ValueError("invalid GitHub repository")
        self.repository = repository
        self.api = f"repos/{repository}"

    def snapshot(self):
        result = subprocess.run(
            ["gh", "api", f"{self.api}/releases/tags/{TAG}"],
            capture_output=True, text=True,
        )
        if result.returncode:
            # Authentication, rate limiting and network failures must never
            # masquerade as an empty repository with reusable filenames.
            if "(HTTP 404)" not in result.stderr:
                raise RuntimeError(result.stderr.strip())
            return {"release": None, "assets": [], "current": {}, "retired": {}}
        release = json.loads(result.stdout)
        pages = json.loads(run(
            "gh", "api", "--paginate", "--slurp",
            f"{self.api}/releases/{release['id']}/assets?per_page=100",
            capture_output=True, text=True,
        ).stdout)
        assets = [asset for page in pages for asset in page]
        by_name = {asset["name"]: asset for asset in assets}
        if len(by_name) != len(assets):
            raise ValueError("duplicate release asset names")
        current, retired = {}, {}
        with tempfile.TemporaryDirectory() as folder:
            if "mainstream.db" in by_name:
                path = Path(folder) / "mainstream.db"
                self.download(by_name["mainstream.db"], path)
                current = database(path)
            if LEDGER in by_name:
                path = Path(folder) / LEDGER
                self.download(by_name[LEDGER], path)
                ledger = read_json(path)
                if ledger.get("version") != 1 or not isinstance(ledger.get("retired"), dict):
                    raise ValueError("invalid package retention ledger")
                retired = ledger["retired"]
                for name, timestamp in retired.items():
                    if (not PACKAGE.fullmatch(name) or name.endswith(".sig")
                            or type(timestamp) is not int or timestamp < 0):
                        raise ValueError("invalid package retirement record")
        return {"release": release["id"], "assets": assets,
                "current": current, "retired": retired}

    def download(self, asset, path):
        with Path(path).open("wb") as stream:
            run("gh", "api", f"{self.api}/releases/assets/{asset['id']}",
                "-H", "Accept: application/octet-stream", stdout=stream)
        digest = asset.get("digest")
        if digest and digest != "sha256:" + sha256(path):
            raise ValueError(f"download digest mismatch: {asset['name']}")

    def idle_build_runs(self):
        """build.yml's recent runs, newest first, or None (said so) while one is queued or running."""
        runs = json.loads(subprocess.check_output(
            ["gh", "api", f"{self.api}/actions/workflows/build.yml/runs?per_page=100"], text=True))["workflow_runs"]
        if any(run["status"] != "completed" for run in runs):
            print("A signed repository build is already active; waiting for its result.")
            return None
        return runs

    def request_build(self, *fields):
        """Start build.yml on the default branch with these -f fields, and return that branch."""
        branch = json.loads(subprocess.check_output(["gh", "api", self.api], text=True))["default_branch"]
        subprocess.run(["gh", "workflow", "run", "build.yml", "--repo", self.repository, "--ref", branch,
                        *(arg for field in fields for arg in ("-f", field))], check=True)
        return branch

    def reached_build(self, run):
        """Whether a finished build got as far as building, which is where it reads its sources."""
        jobs = json.loads(subprocess.check_output(
            ["gh", "api", f"{self.api}/actions/runs/{run['id']}/jobs"], text=True))["jobs"]
        return any(step["name"] == "Build signed repo" and step["conclusion"] in ("success", "failure")
                   for job in jobs for step in job.get("steps", []))

    def matches(self, asset, path):
        digest = asset.get("digest")
        if digest:
            return digest == "sha256:" + sha256(path)
        # Older release assets have no API digest. Hash the original bytes;
        # absence of a digest is never permission to overwrite them.
        with tempfile.TemporaryDirectory() as folder:
            original = Path(folder) / "asset"
            self.download(asset, original)
            return sha256(original) == sha256(path)

    def upload(self, path, mutable=False):
        if mutable and path.name not in MUTABLE:
            raise ValueError(f"not mutable repository metadata: {path.name}")
        for attempt in range(5):
            # Also handles an upload that succeeded remotely before its local
            # connection timed out. Never retry it using --clobber.
            state = self.snapshot_assets()
            asset = state.get(path.name)
            if asset and self.matches(asset, path):
                print(f"unchanged: {path.name}", flush=True)
                return
            if asset and not mutable:
                raise ValueError(f"refusing to replace published package/signature: {path.name}")
            command = ["gh", "release", "upload", TAG, str(path), "--repo", self.repository]
            if mutable:
                command.append("--clobber")
            result = subprocess.run(command)
            if result.returncode == 0:
                time.sleep(2)
                return
            if attempt < 4:
                time.sleep((attempt + 1) * 60)
        # One final read catches an ambiguous last upload result.
        asset = self.snapshot_assets().get(path.name)
        if not asset or not self.matches(asset, path):
            raise RuntimeError(f"upload failed: {path.name}")

    def snapshot_assets(self):
        release_id = int(run(
            "gh", "api",
            f"{self.api}/releases/tags/{TAG}",
            "--jq", ".id", capture_output=True, text=True,
        ).stdout)
        pages = json.loads(run(
            "gh", "api", "--paginate", "--slurp",
            f"{self.api}/releases/{release_id}/assets?per_page=100",
            capture_output=True, text=True,
        ).stdout)
        return {asset["name"]: asset for page in pages for asset in page}

    def delete(self, name):
        run("gh", "release", "delete-asset", TAG, name,
            "--repo", self.repository, "--yes")


def parse_srcinfo(srcinfo):
    fields = {}
    for line in Path(srcinfo).read_text().splitlines():
        key, sep, value = line.strip().partition(" = ")
        if sep:
            fields.setdefault(key, []).append(value)
    return fields


def bare_name(depend):
    return re.sub(r"[<>=].*", "", depend)


def package_replaces(srcinfo):
    """The names each package of a recipe replaces: its own section's, or else the pkgbase's."""
    base, sections, section = [], {}, None
    for line in Path(srcinfo).read_text().splitlines():
        key, sep, value = line.strip().partition(" = ")
        if not sep:
            continue
        if key == "pkgname":
            section = sections.setdefault(value, [])
        elif key == "replaces":
            (base if section is None else section).append(bare_name(value))
    return {name: names or base for name, names in sections.items()}


def pkginfo(path):
    """The fields of a built package's .PKGINFO, each as a list of values."""
    fields = {}
    for line in run("bsdtar", "-xOf", str(path), ".PKGINFO", capture_output=True, text=True).stdout.splitlines():
        key, sep, value = line.partition(" = ")
        if sep:
            fields.setdefault(key, []).append(value)
    return fields


def built_replaces(info):
    """The names a built package replaces."""
    return {bare_name(value) for value in info.get("replaces", [])}


def parse_pkgrel(value):
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
        raise ValueError(f"unsupported pkgrel: {value}")
    major, _, minor = value.partition(".")
    return int(major), int(minor or "0")


def bump_pkgrel(pkgbuild, srcinfo, snapshot):
    state = read_json(snapshot)
    if not isinstance(state.get("assets"), list):
        raise ValueError("missing published asset inventory")
    fields = parse_srcinfo(srcinfo)
    version = fields["pkgver"][0]
    release = fields["pkgrel"][0]
    epoch = fields.get("epoch", ["0"])[0]
    variants = {version}
    if epoch != "0":
        variants.update({f"{epoch}_{version}", f"{epoch}:{version}"})
    prefixes = tuple(f"{name}-{variant}-" for name in fields["pkgname"] for variant in variants)
    arches = "|".join(re.escape(arch) for arch in set(fields["arch"] + ["any"]))
    suffix = re.compile(rf"(\d+(?:\.\d+)?)-(?:{arches})\.pkg\.tar\.zst(?:\.sig)?\Z")

    published = []
    for asset in state["assets"]:
        name = asset["name"]
        for prefix in prefixes:
            if name.startswith(prefix) and (match := suffix.fullmatch(name[len(prefix):])):
                published.append(parse_pkgrel(match[1]))
    if not published or parse_pkgrel(release) > max(published):
        return
    major, minor = max(published)
    new_release = f"{major}.{minor + 1}"
    # Override the assignment in the temporary build copy, before any global
    # depends=("sibling=$pkgver-$pkgrel") expressions are evaluated. Appending
    # an override would leave those dependencies pointing to the old release.
    # Do this AFTER prepare()/pkgver(), which resets pkgrel on VCS updates.
    recipe, count = re.subn(r"(?m)^pkgrel=.*$", f"pkgrel={new_release}", Path(pkgbuild).read_text())
    if count != 1:
        raise ValueError("expected one top-level pkgrel assignment in PKGBUILD")
    Path(pkgbuild).write_text(recipe)
    print(f"  rebuild pkgrel: {release} -> {new_release}")


def split_filename(filename):
    """Name, epoch, version, release and arch of a colon-free package filename, or None."""
    if not filename.endswith(".pkg.tar.zst"):
        return None
    parts = filename[:-len(".pkg.tar.zst")].split("-")
    if len(parts) < 4:
        return None
    pver_full = parts[-3]
    if "_" in pver_full and pver_full.split("_")[0].isdigit():
        pepoch, _, pver = pver_full.partition("_")
    else:
        pepoch, pver = "0", pver_full
    return {"name": "-".join(parts[:-3]), "epoch": pepoch, "version": pver,
            "release": parts[-2], "arch": parts[-1]}


def current_packages(state):
    packages = {}
    for filename, record in state["current"].items():
        split = split_filename(filename)
        if split:
            packages[split["name"]] = dict(split, filename=filename, base=record.get("base"),
                                           sha256=record["sha256"], size=record["size"])
    return packages


def published_files(fields, state, pkgnames):
    """The live files that already carry this recipe's version of every package, or None."""
    version = fields["pkgver"][0]
    epoch = fields.get("epoch", ["0"])[0]
    release = fields["pkgrel"][0]
    current = current_packages(state)
    assets_by_name = {asset["name"]: asset for asset in state["assets"]}
    needed_files = []
    for name in pkgnames:
        rec = current.get(name)
        if not rec:
            return None
        if rec["version"] != version or rec["epoch"] != epoch:
            return None
        if parse_pkgrel(release) > parse_pkgrel(rec["release"]):
            return None
        fn = rec["filename"]
        if fn not in assets_by_name or fn + ".sig" not in assets_by_name:
            return None
        needed_files.append((fn, rec["sha256"], rec["size"]))
    return needed_files


def fetch_published(needed_files, out_dir):
    """Download live packages and signatures into out_dir; removes partial files and raises on failure."""
    repo = os.environ.get("GITHUB_REPOSITORY", "MainstreamOS/packages")
    base_url = f"https://github.com/{repo}/releases/download/{TAG}"
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    downloaded = []
    try:
        for fn, expected_sha, expected_size in needed_files:
            dest_pkg = out_path / fn
            dest_sig = out_path / (fn + ".sig")
            if not (dest_pkg.exists() and dest_pkg.stat().st_size == expected_size
                    and sha256(dest_pkg) == expected_sha
                    and dest_sig.exists() and dest_sig.stat().st_size > 0):
                run("curl", "-fsSL", "--retry", "5", "--retry-delay", "4",
                    "-o", str(dest_pkg), f"{base_url}/{fn}")
                downloaded.append(dest_pkg)
                if dest_pkg.stat().st_size != expected_size or sha256(dest_pkg) != expected_sha:
                    raise ValueError(f"sha256 mismatch for {fn}")
                run("curl", "-fsSL", "--retry", "5", "--retry-delay", "4",
                    "-o", str(dest_sig), f"{base_url}/{fn}.sig")
                downloaded.append(dest_sig)
                if not dest_sig.exists() or dest_sig.stat().st_size == 0:
                    raise ValueError(f"missing or empty signature for {fn}")
    except Exception:
        for p in downloaded:
            p.unlink(missing_ok=True)
        raise


def reuse_pkg(srcinfo_path, snapshot_path, out_dir, packages_list_path=None):
    state = read_json(snapshot_path)
    if not isinstance(state.get("assets"), list) or not isinstance(state.get("current"), dict):
        return False

    force_rebuild = os.environ.get("FORCE_REBUILD", "").strip().split()
    if "all" in force_rebuild:
        return False

    fields = parse_srcinfo(srcinfo_path)
    if "pkgver" not in fields or "pkgrel" not in fields or "pkgname" not in fields:
        return False

    pkgnames = fields["pkgname"]
    if packages_list_path and Path(packages_list_path).is_file():
        wanted = set()
        for line in Path(packages_list_path).read_text().splitlines():
            line = line.partition("#")[0].strip()
            if line:
                wanted.add(line.split("::")[0].strip())
        target_pkgnames = [name for name in pkgnames if name in wanted]
        if target_pkgnames:
            pkgnames = target_pkgnames

    for name in pkgnames:
        if name in force_rebuild:
            return False

    needed_files = published_files(fields, state, pkgnames)
    if needed_files is None:
        return False
    try:
        fetch_published(needed_files, out_dir)
    except Exception:
        return False
    return True


def is_published(srcinfo_path, snapshot_path):
    """Whether the kernel workflow can skip this recipe: every package it makes is live at its version."""
    state = read_json(snapshot_path)
    if not isinstance(state.get("assets"), list) or not isinstance(state.get("current"), dict):
        raise ValueError("missing published asset inventory")
    fields = parse_srcinfo(srcinfo_path)
    force_rebuild = os.environ.get("FORCE_REBUILD", "").strip().split()
    if "all" in force_rebuild or any(name in force_rebuild for name in fields["pkgname"]):
        return False
    return published_files(fields, state, fields["pkgname"]) is not None


def keep_published(srcinfo_path, snapshot_path, out_dir):
    """Copy the live build of each package a recipe makes, whatever its version, into out_dir.

    The main build uses this for kernels, which only the kernel workflow builds: a recipe that is
    newer than its published packages must not take them out of the database. A package that is not
    live yet keeps the live packages it replaces, so a renamed kernel stays installable until the
    kernel workflow publishes it. Returns how many packages were kept; a download failure raises."""
    state = read_json(snapshot_path)
    if not isinstance(state.get("assets"), list) or not isinstance(state.get("current"), dict):
        raise ValueError("missing published asset inventory")
    current = current_packages(state)
    assets = {asset["name"] for asset in state["assets"]}
    replaces = package_replaces(srcinfo_path)
    needed_files = []
    for name in parse_srcinfo(srcinfo_path)["pkgname"]:
        for kept in ([name] if name in current else replaces.get(name, [])):
            rec = current.get(kept)
            if not rec:
                continue
            if rec["filename"] not in assets or rec["filename"] + ".sig" not in assets:
                raise ValueError(f"live package without its release asset: {rec['filename']}")
            needed_files.append((rec["filename"], rec["sha256"], rec["size"]))
    fetch_published(needed_files, out_dir)
    for fn, _, _ in needed_files:
        print(f"  kept {fn}")
    return len(needed_files)


def assemble(snapshot_path, out_dir):
    """Fill out_dir with every live package that the packages already in it do not replace."""
    state = read_json(snapshot_path)
    if not isinstance(state.get("assets"), list) or not isinstance(state.get("current"), dict):
        raise ValueError("missing published asset inventory")
    if not state["current"]:
        raise ValueError("no published database to add to")
    built = {path: split["name"] for path in Path(out_dir).glob("*.pkg.tar.zst")
             if (split := split_filename(path.name))}
    if not built:
        raise ValueError("no new packages to publish")
    infos = {path: pkginfo(path) for path in built}
    # A live package a new one replaces goes too; left in, it could still be installed in place of its replacement.
    replaced = set(built.values()).union(*map(built_replaces, infos.values()))
    # So does a split package its rebuilt pkgbase no longer makes, which would otherwise stay listed for good.
    bases = {base for info in infos.values() for base in info.get("pkgbase", [])}
    assets = {asset["name"] for asset in state["assets"]}
    needed_files = []
    for name, rec in sorted(current_packages(state).items()):
        if name in replaced:
            print(f"  replacing {rec['filename']}")
            continue
        if rec["base"] in bases:
            print(f"  dropping {rec['filename']}: {rec['base']} no longer builds it")
            continue
        if rec["filename"] not in assets or rec["filename"] + ".sig" not in assets:
            raise ValueError(f"live package without its release asset: {rec['filename']}")
        needed_files.append((rec["filename"], rec["sha256"], rec["size"]))
    fetch_published(needed_files, out_dir)
    print(f"  assembled {len(needed_files)} published packages around {len(built)} new ones")


def validate_output(out):
    current = database(out / "mainstream.db")
    if database(out / "mainstream.files") != current:
        raise ValueError("package and file databases disagree")
    packages = []
    for name, record in current.items():
        path = out / name
        if path.stat().st_size != record["size"] or sha256(path) != record["sha256"]:
            raise ValueError(f"package does not match database: {name}")
        run("gpg", "--batch", "--verify", str(path) + ".sig", str(path))
        packages.extend([path, out / (name + ".sig")])
    metadata = [out / name for name in ("mainstream.files.sig", "mainstream.files",
                                        "mainstream.db.sig", "mainstream.db")]
    for path in (out / "mainstream.files", out / "mainstream.db"):
        run("gpg", "--batch", "--verify", str(path) + ".sig", str(path))
    return current, packages, metadata


def retention_plan(state, current, now):
    retired = {}
    expired = []
    for asset in state["assets"]:
        name = asset["name"]
        if not PACKAGE.fullmatch(name):
            continue
        package = name.removesuffix(".sig")
        if package in current:
            continue
        # Start the grace period at retirement, NOT at upload time: an old
        # build may have remained current until this very publication.
        timestamp = now if package in state["current"] else state["retired"].get(package, now)
        if timestamp > now:
            timestamp = now
        if now - timestamp >= RETENTION:
            expired.append(name)
        else:
            retired[package] = timestamp
    return {"version": 1, "retired": retired}, expired


def publish(github, out):
    current, packages, metadata = validate_output(out)
    state = github.snapshot()
    assets = {asset["name"]: asset for asset in state["assets"]}
    # Complete collision preflight before uploading or changing any metadata.
    for path in packages:
        if path.name in assets and not github.matches(assets[path.name], path):
            raise ValueError(f"refusing to replace published package/signature: {path.name}; bump pkgrel")
    now = int(time.time())
    ledger, expired = retention_plan(state, current, now)
    names = set(assets) - set(expired)
    names.update(path.name for path in packages + metadata)
    names.add(LEDGER)
    if len(names) > ASSET_LIMIT:
        raise ValueError(f"release would need {len(names)}/{ASSET_LIMIT} assets; "
                         "publication stopped without shortening the 30-day retention period")
    if state["release"] is None:
        run("gh", "release", "create", TAG, "--repo", github.repository,
            "--title", "[mainstream] pacman repo", "--notes", "Signed [mainstream] pacman repository.")
    # Expired files may be removed to make room, but never delete a package
    # referenced by either the live database or the proposed database.
    for name in expired:
        if name.removesuffix(".sig") in state["current"]:
            raise ValueError(f"refusing to delete a live package: {name}")
        github.delete(name)
    for path in packages:
        github.upload(path)
    uploaded = github.snapshot_assets()
    for path in packages:
        if path.name not in uploaded or not github.matches(uploaded[path.name], path):
            raise ValueError(f"published package verification failed: {path.name}")
    # DB is last: no failure above can publish references to missing packages.
    for path in metadata:
        github.upload(path, mutable=True)
    ledger_path = out / LEDGER
    write_json(ledger_path, ledger)
    github.upload(ledger_path, mutable=True)
    uploaded = github.snapshot_assets()
    for path in metadata + [ledger_path]:
        if path.name not in uploaded or not github.matches(uploaded[path.name], path):
            raise ValueError(f"published metadata verification failed: {path.name}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    snapshot = commands.add_parser("snapshot")
    snapshot.add_argument("output", type=Path)
    bump = commands.add_parser("bump-pkgrel")
    bump.add_argument("pkgbuild", type=Path)
    bump.add_argument("srcinfo", type=Path)
    bump.add_argument("snapshot", type=Path)
    reuse = commands.add_parser("reuse-pkg")
    reuse.add_argument("srcinfo", type=Path)
    reuse.add_argument("snapshot", type=Path)
    reuse.add_argument("out", type=Path)
    reuse.add_argument("packages_list", type=Path, nargs="?", default=None)
    check = commands.add_parser("is-published")
    check.add_argument("srcinfo", type=Path)
    check.add_argument("snapshot", type=Path)
    keep = commands.add_parser("keep-published")
    keep.add_argument("srcinfo", type=Path)
    keep.add_argument("snapshot", type=Path)
    keep.add_argument("out", type=Path)
    gather = commands.add_parser("assemble")
    gather.add_argument("snapshot", type=Path)
    gather.add_argument("out", type=Path)
    publication = commands.add_parser("publish")
    publication.add_argument("out", type=Path)
    args = parser.parse_args()
    if args.command == "bump-pkgrel":
        bump_pkgrel(args.pkgbuild, args.srcinfo, args.snapshot)
    elif args.command == "reuse-pkg":
        if not reuse_pkg(args.srcinfo, args.snapshot, args.out, args.packages_list):
            sys.exit(1)
    elif args.command == "is-published":
        # 3 rather than 1, which also means the check itself failed.
        if not is_published(args.srcinfo, args.snapshot):
            sys.exit(3)
    elif args.command == "keep-published":
        if not keep_published(args.srcinfo, args.snapshot, args.out):
            sys.exit(3)
    elif args.command == "assemble":
        assemble(args.snapshot, args.out)
    else:
        github = GitHub(os.environ.get("GITHUB_REPOSITORY", "MainstreamOS/packages"))
        if args.command == "snapshot":
            write_json(args.output, github.snapshot())
        else:
            publish(github, args.out)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError, RuntimeError) as error:
        sys.exit(f"repository safety check failed: {error}")
