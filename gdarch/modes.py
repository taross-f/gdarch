"""Disk-backed staging and tar.xz candidate selection for archival modes."""

import hashlib
import lzma
import os
import shutil
import tarfile
from pathlib import Path

from gdarch.compression import content_key, write_files


def digest(stream, algorithm="sha256"):
    h = hashlib.new(algorithm)
    for block in iter(lambda: stream.read(1 << 20), b""):
        h.update(block)
    return h.hexdigest()


def check_path(name):
    if (
        not name
        or "\\" in name
        or ":" in name
        or "\0" in name
        or any(part in ("", ".", "..") for part in name.split("/"))
    ):
        raise ValueError(f"Unsafe archive path: {name!r}")


def stage(files, open_stream, root, dedup):
    cached = {}
    staged = []
    for i, f in enumerate(files):
        key = content_key(f) if dedup else None
        if key and key in cached:
            staged.append({**f, **cached[key]})
            continue
        path = Path(root) / str(i)
        source = open_stream(f)
        if source is None:
            raise OSError(f"Download failed: {f['relative_path']}")
        with path.open("wb") as out:
            shutil.copyfileobj(source, out)
        if path.stat().st_size != f["size_bytes"]:
            raise ValueError("Short download")
        with path.open("rb") as src:
            sha = digest(src)
            if f.get("sha256Checksum") and sha != f["sha256Checksum"]:
                raise ValueError("Drive checksum mismatch: " + f["relative_path"])
            src.seek(0)
            # Min-hash of a bounded prefix groups files sharing blocks.
            fingerprint = min(
                (hashlib.blake2s(b).digest() for b in [src.read(4096) for _ in range(32)] if b),
                default=b"",
            )
        info = dict(local=path, sha=sha, fingerprint=fingerprint)
        if key:
            cached[key] = info
        staged.append({**f, **info})
    return staged


def write_max(files, path, filters, dedup):
    """Keep the standard candidate when similarity sorting or tuning hurts."""
    similar = sorted(files, key=lambda f: (f["fingerprint"], f["relative_path"]))
    candidate = str(path) + ".trial"
    for order, options in [
        (files, {}),
        (similar, {}),
        (similar, dict(pb=0, lc=0)),
        (similar, dict(pb=0, lc=4)),
    ]:
        with (
            lzma.LZMAFile(candidate, "wb", filters=[{**filters[0], **options}]) as xz,
            tarfile.open(fileobj=xz, mode="w|", format=tarfile.GNU_FORMAT) as tar,
        ):
            stats = write_files(tar, order, lambda f: f["local"].open("rb"), deduplicate=dedup)
            if stats.files_failed:
                raise OSError("Incomplete tar")
        if order is files or os.path.getsize(candidate) < os.path.getsize(path):
            os.replace(candidate, path)
        else:
            os.unlink(candidate)


def tar_hashes(path):
    hashes = {}
    with tarfile.open(path, "r:xz") as tar:
        for member in tar:
            check_path(member.name)
            if member.name in hashes:
                raise ValueError("Duplicate path")
            if member.islnk():
                hashes[member.name] = hashes[member.linkname]
            elif member.isfile():
                with tar.extractfile(member) as src:
                    hashes[member.name] = digest(src)
            else:
                raise ValueError("Unexpected tar entry")
    return hashes
