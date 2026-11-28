"""Validate a release bundle without extracting it or running its code."""

import argparse
from hashlib import file_digest, sha256
from pathlib import Path, PurePosixPath
import re
import tarfile


ALLOWED_ROOTS = {"src", "templates", "static", "deploy", "migrations", "wheelhouse"}
ALLOWED_FILES = {"requirements.lock", "pyproject.toml", "RELEASE_SHA", "SHA256SUMS"}
REQUIRED_FILES = ALLOWED_FILES | {
    "src/minutes/main.py", "src/minutes/worker.py", "src/media_service/main.py",
    "deploy/minutes.service", "deploy/minutes-worker.service", "deploy/media-service.service",
}
PATH = re.compile(r"[A-Za-z0-9._/-]{1,255}")
SHA = re.compile(r"[0-9a-f]{40}")
ENTRY = re.compile(r"([0-9a-f]{64})  \./([A-Za-z0-9._/-]{1,255})")


def archive_name(name):
    short = name.removeprefix("./")
    if short == ".":
        return ""
    path = PurePosixPath(short)
    if (
        not PATH.fullmatch(short)
        or path.is_absolute()
        or ".." in path.parts
        or short != path.as_posix()
        or (path.parts[0] not in ALLOWED_ROOTS and short not in ALLOWED_FILES)
        or any(part.startswith(".") for part in path.parts)
    ):
        raise ValueError("Unexpected bundle path")
    return short


def verify(archive: Path, sha: str) -> None:
    if not SHA.fullmatch(sha):
        raise ValueError("Expected a full lowercase Git commit SHA")
    names, hashes = set(), {}
    total = 0
    recorded_sha = manifest = None
    with tarfile.open(archive, mode="r|gz") as package:
        for member in package:
            name = archive_name(member.name)
            if name in names or len(names) >= 512:
                raise ValueError("Duplicate entry or too many bundle entries")
            names.add(name)
            total += member.size
            if total > 256 * 1024 * 1024:
                raise ValueError("Bundle is too large")
            if member.isdir():
                if name in ALLOWED_FILES:
                    raise ValueError("Expected a file")
                continue
            if not name or member.type not in {tarfile.REGTYPE, tarfile.AREGTYPE} or member.mode & 0o7000:
                raise ValueError("Regular files and directories only")
            with package.extractfile(member) as stream:
                if name == "RELEASE_SHA":
                    if member.size != 41:
                        raise ValueError("Invalid release SHA file")
                    recorded_sha = stream.read()
                elif name == "SHA256SUMS":
                    if member.size > 256_000:
                        raise ValueError("Checksum manifest is too large")
                    manifest = stream.read().decode("ascii").splitlines()
                else:
                    hashes[name] = file_digest(stream, "sha256").hexdigest()
    expected_sha_file = (sha + "\n").encode("ascii")
    if recorded_sha != expected_sha_file or manifest is None:
        raise ValueError("Release SHA or checksum manifest missing or mismatched")
    if not REQUIRED_FILES <= (hashes.keys() | {"RELEASE_SHA", "SHA256SUMS"}):
        raise ValueError("Required release file missing")
    if not any(name.startswith("wheelhouse/minutes_ai-") and name.endswith(".whl") for name in hashes):
        raise ValueError("Application wheel missing")

    hashes["RELEASE_SHA"] = sha256(expected_sha_file).hexdigest()
    expected = {}
    for line in manifest:
        match = ENTRY.fullmatch(line)
        if match is None or match[2] in expected:
            raise ValueError("Invalid checksum manifest")
        expected[match[2]] = match[1]
    if expected != hashes:
        raise ValueError("Bundle contents differ from the checksum manifest")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("archive", type=Path)
    parser.add_argument("expected_sha")
    arguments = parser.parse_args()
    try:
        verify(arguments.archive, arguments.expected_sha)
    except (OSError, ValueError, tarfile.TarError) as error:
        parser.exit(1, f"Release bundle rejected. {error}\n")
    print(f"Release bundle verified for {arguments.expected_sha}")


if __name__ == "__main__":
    main()
