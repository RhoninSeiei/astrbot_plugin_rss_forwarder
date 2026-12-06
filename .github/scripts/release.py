"""Publish the source and changelog for a tested plugin version."""

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory


def command(*args):
    return subprocess.run(args, check=True, capture_output=True, text=True).stdout


def version_from_metadata(text):
    fields = re.findall(r"^version:[ \t]*(.*?)[ \t]*$", text, re.MULTILINE)
    if len(fields) != 1 or not re.fullmatch(r"v?(0|[1-9]\d*)(\.(0|[1-9]\d*)){2}", fields[0]):
        raise ValueError("metadata.yaml must contain one stable version, e.g. v0.11.0")
    return "v" + fields[0].removeprefix("v")


def version_notes(text, version):
    headings = list(re.finditer(r"^## (?!#)(.*?)\s*$", text, re.MULTILINE))
    title = re.compile(rf"(?:{re.escape(version)}|\[{re.escape(version)}\])(?:[ \t]+.*)?")
    matches = [i for i, heading in enumerate(headings) if title.fullmatch(heading[1])]
    if len(matches) != 1:
        raise ValueError(f"CHANGELOG.md must contain exactly one section for {version}")
    i = matches[0]
    end = headings[i + 1].start() if i + 1 < len(headings) else len(text)
    notes = text[headings[i].end():end].strip()
    if not notes:
        raise ValueError(f"CHANGELOG.md entry for {version} is empty")
    return notes + "\n"


def existing_release(repository, version):
    # The release-by-tag endpoint omits drafts; list with the repository token.
    result = command(
        "gh", "api", "--paginate", f"repos/{repository}/releases?per_page=100",
        "--jq", f'.[] | select(.tag_name == "{version}") | {{draft, html_url}}',
    ).splitlines()
    if len(result) > 1:
        raise ValueError(f"Multiple GitHub releases already refer to {version}")
    return json.loads(result[0]) if result else None


def remote_tag_commit(version):
    ref = f"refs/tags/{version}"
    refs = {
        name: sha
        for sha, name in (line.split() for line in command("git", "ls-remote", "origin", ref, ref + "^{}").splitlines())
    }
    return refs.get(ref + "^{}", refs.get(ref))


def make_artifacts(folder, commit, version, notes):
    asset = folder / f"astrbot_plugin_rss_forwarder-{version}.zip"
    command(
        "git", "archive", "--format=zip", "--prefix=astrbot_plugin_rss_forwarder/",
        f"--output={asset}", commit,
    )
    checksum = asset.with_suffix(".zip.sha256")
    checksum.write_text(f"{hashlib.sha256(asset.read_bytes()).hexdigest()}  {asset.name}\n", encoding="ascii")
    description = folder / "release-notes.md"
    description.write_text(notes, encoding="utf-8")
    return asset, checksum, description


def publish(repository, commit):
    if command("git", "rev-parse", "HEAD").strip() != commit:
        raise ValueError("checkout does not match the tested commit")
    version = version_from_metadata(Path("metadata.yaml").read_text(encoding="utf-8"))
    current_head = command(
        "gh", "api", f"repos/{repository}/git/ref/heads/main", "--jq", ".object.sha",
    ).strip()
    if current_head != commit:
        print("main has advanced; the latest CI run owns the release.")
        return
    release = existing_release(repository, version)
    if release is not None:
        if release.get("draft"):
            raise ValueError(f"{version} is an existing draft; inspect its assets before publication")
        print(f"{version} already published; nothing to do.")
        return
    tag_commit = remote_tag_commit(version)
    if tag_commit and tag_commit != commit:
        raise ValueError(f"{version} already points at another commit; refusing to retag")
    notes = version_notes(Path("CHANGELOG.md").read_text(encoding="utf-8"), version)
    with TemporaryDirectory(prefix="rss-release-") as temp:
        asset, checksum, description = make_artifacts(Path(temp), commit, version, notes)
        print(command(
            "gh", "release", "create", version, str(asset), str(checksum), "--repo", repository,
            "--title", version, "--notes-file", str(description), "--latest",
            *(("--verify-tag",) if tag_commit else ("--target", commit)),
        ).strip())


if __name__ == "__main__":
    publish(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_SHA"])
