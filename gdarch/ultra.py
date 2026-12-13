"""GDA v1: a ZIP of content-defined chunks and a checked file manifest."""

import bz2
import hashlib
import io
import json
import lzma
import os
import shutil
import subprocess
import tempfile
import zipfile
import zlib
from pathlib import Path

from gdarch.modes import check_path, digest

# Gear rolling hash. Hard bounds limit both chunk metadata and decoder memory.
GEAR = tuple(int.from_bytes(hashlib.sha256(bytes([i])).digest()[:8], "little") for i in range(256))
LIMIT = 1 << 20
TRANSFORM_LIMIT = 32 << 20


def chunks(src):
    pending = b""
    while True:
        buf = pending + src.read(LIMIT - len(pending))
        if not buf:
            return
        h = 0
        end = len(buf)
        for i in range(32768, len(buf)):
            h = ((h << 1) + GEAR[buf[i]]) & 0x1FFFF
            if not h:
                end = i + 1
                break
        yield buf[:end]
        pending = buf[end:]


def encode(data, cap):
    xz = lzma.compress(
        data,
        filters=[
            dict(id=lzma.FILTER_LZMA2, preset=9 | lzma.PRESET_EXTREME, dict_size=min(cap, LIMIT))
        ],
    )
    return min([b"R" + data, b"X" + xz, b"B" + bz2.compress(data)], key=len)


def decode(data):
    flag, body = data[:1], data[1:]
    if flag == b"R":
        return body
    if flag == b"X":
        decoder = lzma.LZMADecompressor(memlimit=8 << 20)
    elif flag == b"B":
        decoder = bz2.BZ2Decompressor()
    else:
        raise ValueError("Unknown chunk codec")
    raw = decoder.decompress(body, max_length=LIMIT + 1)
    if not decoder.eof or decoder.unused_data or len(raw) > LIMIT:
        raise ValueError("Invalid chunk")
    return raw


def repack(data, method):
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(out, "w") as dst:
        if sum(i.file_size for i in src.infolist()) > TRANSFORM_LIMIT:
            raise ValueError("Oversize ZIP")
        for item in src.infolist():
            dst.writestr(item, src.read(item), compress_type=method)
    return out.getvalue()


def jpeg(data, restore):
    with tempfile.TemporaryDirectory() as root:
        jpg, jxl = Path(root) / "photo.jpg", Path(root) / "photo.jxl"
        source, target = (jxl, jpg) if restore else (jpg, jxl)
        source.write_bytes(data)
        cmd = ["djxl", jxl, jpg] if restore else ["cjxl", jpg, jxl, "--lossless_jpeg=1"]
        subprocess.run(
            cmd, check=True, timeout=120, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        return target.read_bytes()


def restore(data, kind):
    if kind == "zip":
        return repack(data, zipfile.ZIP_DEFLATED)
    if kind == "jxl":
        return jpeg(data, True)
    raise ValueError("Unknown transform")


def transform(entry, cap):
    """Only use a transform if it is smaller and locally byte-reversible."""
    ext = Path(entry["relative_path"]).suffix.lower()
    if entry["size_bytes"] > TRANSFORM_LIMIT:
        return None
    if ext in {".docx", ".pptx", ".xlsx", ".zip"}:
        kind = "zip"
    elif ext in {".jpg", ".jpeg"} and shutil.which("cjxl") and shutil.which("djxl"):
        kind = "jxl"
    else:
        return None
    raw = entry["local"].read_bytes()
    try:
        alt = repack(raw, zipfile.ZIP_STORED) if kind == "zip" else jpeg(raw, False)
        if len(alt) <= TRANSFORM_LIMIT and restore(alt, kind) == raw:

            def cost(data):
                return sum(len(encode(c, cap)) for c in chunks(io.BytesIO(data)))

            if cost(alt) < cost(raw):
                return kind, alt
    except (
        OSError,
        ValueError,
        RuntimeError,
        zipfile.BadZipFile,
        subprocess.SubprocessError,
        zlib.error,
        OverflowError,
        EOFError,
    ):
        pass
    return None


def write_ultra(files, path, cap, dedup):
    records = []
    seen = set()
    with zipfile.ZipFile(path, "w") as archive:
        for f in files:
            trial = transform(f, cap)
            kind, source = (
                (trial[0], io.BytesIO(trial[1])) if trial else ("raw", f["local"].open("rb"))
            )
            refs = []
            with source:
                for chunk in chunks(source):
                    key = hashlib.sha256(chunk).hexdigest() if dedup else str(len(seen))
                    if key not in seen:
                        archive.writestr(key, encode(chunk, cap))
                        seen.add(key)
                    refs.append(key)
            records.append(dict(path=f["relative_path"], sha=f["sha"], kind=kind, chunks=refs))
        archive.writestr("manifest.json", json.dumps(dict(version=1, files=records)))


def read_ultra(path, destination=None):
    """Verify every original hash. Publish a new output directory only on success."""
    hashes = {}

    def unpack(archive, record, out):
        kind = record["kind"]
        sink = out if kind == "raw" else io.BytesIO()
        for key in record["chunks"]:
            info = archive.getinfo(key)
            if info.file_size > LIMIT + 1:
                raise ValueError("Oversize chunk")
            data = decode(archive.read(info))
            if kind != "raw" and sink.tell() + len(data) > TRANSFORM_LIMIT:
                raise ValueError("Oversize transform")
            sink.write(data)
        if sink is not out:
            out.write(restore(sink.getvalue(), kind))
        out.seek(0)
        sha = digest(out)
        if sha != record["sha"]:
            raise ValueError(f"Checksum mismatch: {record['path']}")
        return sha

    dest = Path(destination) if destination is not None else None
    if dest and dest.exists():
        raise FileExistsError(dest)
    with (
        zipfile.ZipFile(path) as archive,
        tempfile.TemporaryDirectory(dir=dest.parent if dest else None) as root,
    ):
        manifest = json.loads(archive.read("manifest.json"))
        if manifest["version"] != 1 or not manifest["files"]:
            raise ValueError("Unknown GDA version")
        for record in manifest["files"]:
            name = record["path"]
            check_path(name)
            if name in hashes:
                raise ValueError("Duplicate path")
            target = Path(root) / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb+") as out:
                hashes[name] = unpack(archive, record, out)
            if not dest:
                target.unlink()
        if dest:
            os.rename(root, dest)
    return hashes
