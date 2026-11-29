"""Publish existing GitHub release ZIPs; never rebuild or extract their contents."""

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tempfile
import zipfile


GAME_IDS = {7: 4169, 8: 11358}
MAX_FILE_SIZE = 500 * 1024 * 1024  # mod.io's Add Modfile endpoint limit
MAX_TEXT_SIZE = 2 * 1024 * 1024


class Client:
    def __init__(self, repository, github_token, modio_token):
        self.github = f"https://api.github.com/repos/{repository}"
        self.github_token = github_token
        self.modio_token = modio_token

    def request(self, url, token, args=(), output=None, accept="application/json"):
        # Keep credentials out of process arguments and diagnostic output. curl does
        # not forward Authorization to other hosts when following asset redirects.
        if any(c in token for c in '\r\n'):
            raise ValueError("Invalid token")
        escaped = token.replace('\\', '\\\\').replace('"', '\\"')
        config = f'header = "Authorization: Bearer {escaped}"\n'
        command = ["curl", "--config", "-", "--silent", "--show-error",
                   "--fail-with-body", "--location", "--proto", "=https",
                   "--proto-redir", "=https", "--connect-timeout", "30",
                   "--max-time", "3600", "--header", f"Accept: {accept}"]
        if not args:  # Retry reads, never blindly retry an upload.
            command += ["--retry", "3"]
        if output:
            command += ["--output", str(output)]
        result = subprocess.run(command + list(args) + [url], input=config,
                                text=True, capture_output=True)
        if result.returncode:
            raise RuntimeError(f"HTTP request failed (curl {result.returncode}): {url}")
        return None if output else json.loads(result.stdout)

    def assets(self, release_id):
        page = 1
        while True:
            batch = self.request(f"{self.github}/releases/{release_id}/assets?per_page=100&page={page}",
                                 self.github_token)
            yield from batch
            if len(batch) < 100:
                return
            page += 1

    def download(self, asset, destination):
        self.request(f"{self.github}/releases/assets/{asset['id']}", self.github_token,
                     output=destination, accept="application/octet-stream")

    def files(self, game, mod):
        offset = 0
        while True:
            result = self.request(
                f"https://g-{game}.modapi.io/v1/games/{game}/mods/{mod}/files?_limit=100&_offset={offset}",
                self.modio_token)
            yield from result["data"]
            offset += len(result["data"])
            if offset >= result["result_total"]:
                return
            if not result["data"]:
                raise ValueError("mod.io returned an incomplete file listing")

    def upload(self, item, directory):
        changelog = directory / "upload-changelog.txt"
        changelog.write_text(item["changelog"], encoding="utf-8")
        result = self.request(
            f"https://g-{item['game']}.modapi.io/v1/games/{item['game']}/mods/{item['mod']}/files",
            self.modio_token,
            args=["--form", f"filedata=@{item['path']};type=application/zip",
                  "--form-string", f"version={item['version']}",
                  "--form", f"changelog=<{changelog}",
                  "--form-string", "active=true",
                  "--form-string", f"filehash={item['md5']}"])
        if not result.get("id"):
            raise ValueError("mod.io did not return an uploaded file ID")
        return result["id"]


def read_text(archive, entry):
    if entry.file_size > MAX_TEXT_SIZE:
        raise ValueError(f"Oversized metadata: {entry.filename}")
    return archive.read(entry).decode("utf-8-sig")


def version_notes(text, version):
    """Extract an exact version heading, preserving its nested subsections."""
    # Ignore headings inside fenced code examples in the README.
    headings = []
    fence = None
    for line in re.finditer(r"^.*$", text, re.MULTILINE):
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line.group())
        if marker:
            value = marker.group(1)
            if fence is None:
                fence = value
            elif value[0] == fence[0] and len(value) >= len(fence):
                fence = None
            continue
        if fence is None:
            heading = re.match(r"^ {0,3}(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$", line.group())
            if heading:
                headings.append((line.start(), line.end(), len(heading.group(1)), heading.group(2)))
    for index, heading in enumerate(headings):
        start, body_start, level, title = heading
        title = title.strip()
        match = re.match(r"\[?v?(\d+\.\d+\.\d+)(?:\]|\s|$)", title)
        if match and match.group(1) == version.removeprefix("v"):
            end = next((other[0] for other in headings[index + 1:] if other[2] <= level), len(text))
            return text[body_start:end].strip()
    return ""


def inspect_zip(path, fallback_notes):
    with zipfile.ZipFile(path) as archive:
        entries = archive.infolist()
        # Only a root mod or one containing folder is eligible. Bundled mods live
        # deeper in that folder and must never become independent uploads.
        candidates = [entry for entry in entries
                      if PurePosixPath(entry.filename).name == "modinfo.json"
                      and len(PurePosixPath(entry.filename).parts) <= 2]
        if not candidates:
            return None
        shallowest = min(len(PurePosixPath(entry.filename).parts) for entry in candidates)
        candidates = [entry for entry in candidates
                      if len(PurePosixPath(entry.filename).parts) == shallowest]
        if len(candidates) != 1:
            raise ValueError(f"Ambiguous main modinfo in {path.name}")
        entry = candidates[0]
        metadata = json.loads(read_text(archive, entry))
        mod = metadata.get("ModioResourceId")
        if mod is None:
            return None
        if type(mod) is not int or mod <= 0:
            raise ValueError(f"Invalid ModioResourceId in {path.name}")
        anno = metadata.get("Anno", 7)  # Anno 1800 historically omitted Anno.
        if type(anno) is not int or anno not in GAME_IDS:
            raise ValueError(f"Unsupported Anno value in {path.name}: {anno}")
        version = metadata.get("Version")
        if not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+", version):
            raise ValueError(f"Invalid Version in {path.name}")
        changelog_path = str(PurePosixPath(entry.filename).parent / "README.md")
        changelogs = [entry for entry in entries if entry.filename == changelog_path]
        if len(changelogs) > 1:
            raise ValueError(f"Duplicate changelog in {path.name}")
        notes = version_notes(read_text(archive, changelogs[0]), version) if changelogs else ""
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "md5").hexdigest()
    return dict(path=path, game=GAME_IDS[anno], mod=mod, version=version,
                changelog=notes or fallback_notes, md5=digest)


def publish(event, client, directory):
    release = event["release"]
    if event.get("action") != "released" or release.get("draft") or release.get("prerelease"):
        raise ValueError("Upload requires a stable release 'released' event")
    items, statuses, targets = [], [], set()
    # Validate every asset and existing version before the first mutation.
    for index, asset in enumerate(client.assets(release["id"])):
        if not asset["name"].lower().endswith(".zip"):
            continue
        if asset["size"] > MAX_FILE_SIZE:
            raise ValueError(f"Release ZIP exceeds the 500 MiB upload limit: {asset['name']}")
        path = directory / f"asset-{index}.zip"
        client.download(asset, path)
        item = inspect_zip(path, release.get("body") or "")
        if item is None:
            statuses.append(f"Skipped {asset['name']}: no main mod.io mod")
            continue
        item["name"] = asset["name"]
        target = (item["game"], item["mod"])
        if target in targets:
            raise ValueError(f"Multiple release ZIPs target mod.io mod {target}")
        targets.add(target)
        existing = [file for file in client.files(*target) if file.get("version") == item["version"]]
        if any(file.get("filehash", {}).get("md5", "").lower() == item["md5"] for file in existing):
            statuses.append(f"Already uploaded {item['name']} ({item['version']})")
        elif existing:
            raise ValueError(f"Version {item['version']} already exists with different bytes: {item['name']}")
        else:
            items.append(item)
    for item in items:
        file_id = client.upload(item, directory)
        statuses.append(f"Uploaded {item['name']} ({item['version']}), mod.io file {file_id}")
    return statuses or ["No mod ZIPs attached to this release"]


def main():
    if os.environ.get("GITHUB_EVENT_NAME") != "release":
        raise ValueError("This action must run from a GitHub release event")
    token = os.environ.get("MODIO_TOKEN", "")
    if not token:
        raise ValueError("modio-token is required")
    with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as stream:
        event = json.load(stream)
    client = Client(os.environ["GITHUB_REPOSITORY"], os.environ.get("GH_TOKEN", ""), token)
    with tempfile.TemporaryDirectory(prefix="annomod-upload-") as directory:
        statuses = publish(event, client, Path(directory))
    for status in statuses:
        print(f"mod.io: {status}")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as stream:
            stream.write("## mod.io uploads\n\n" + "\n".join(f"- {status}" for status in statuses) + "\n")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, OSError, KeyError, zipfile.BadZipFile) as error:
        raise SystemExit(f"mod.io upload failed: {error}")
