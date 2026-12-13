import hashlib
import io
import json
import random
import sys
import zipfile
from unittest.mock import MagicMock

import pytest

from gdarch import cli, ultra
from gdarch.compression import order_files
from gdarch.modes import stage, tar_hashes


def entries(data):
    return [
        dict(
            id=name,
            relative_path=name,
            size=str(len(b)),
            size_bytes=len(b),
            sha256Checksum=hashlib.sha256(b).hexdigest(),
        )
        for name, b in data.items()
    ]


@pytest.mark.parametrize("mode", ["max", "ultra"])
def test_modes(tmp_path, monkeypatch, mode):
    data = {"a/file": b"example" * 1000, "b/file": b"example" * 1000, "empty": b""}
    files = entries(data)
    monkeypatch.setattr(cli, "list_files", lambda *a, **k: files)
    get = MagicMock(
        side_effect=lambda url, stream: MagicMock(
            status_code=200, raw=io.BytesIO(data[next(n for n in data if n + "?" in url)])
        )
    )
    monkeypatch.setattr(cli.requests.Session, "get", get)
    path = tmp_path / "out"
    service = MagicMock()
    assert cli.create_archive(
        service, MagicMock(token="t"), "id", path, compression=mode, strict=True
    )
    assert get.call_count == 2
    remote = service.files().get().execute
    remote.return_value = {"sha256Checksum": hashlib.sha256(path.read_bytes()).hexdigest()}
    cli.verify_before_delete(service, "id", "upload", path, mode)
    with pytest.raises(ValueError, match="current"):
        files.append(entries({"new": b"later"})[0])
        cli.verify_before_delete(service, "id", "upload", path, mode)
    remote.return_value = {}
    with pytest.raises(ValueError, match="Upload"):
        cli.verify_before_delete(service, "id", "upload", path, mode)
    if mode == "ultra":
        dest = tmp_path / "dest"
        for args in [["verify", str(path)], ["extract", str(path), "-o", str(dest)]]:
            monkeypatch.setattr(sys, "argv", ["gdarch"] + args)
            cli.main()
        for name, b in data.items():
            assert (dest / name).read_bytes() == b
        with pytest.raises(FileExistsError):
            ultra.read_ultra(path, dest)
    else:
        assert len(tar_hashes(path)) == 3
        standard = tmp_path / "standard"
        assert cli.create_archive(service, MagicMock(token="t"), "id", standard)
        assert path.stat().st_size <= standard.stat().st_size


def test_cdc(tmp_path):
    raw = random.Random(123).randbytes(1500000)
    data = {"before": raw, "after": b"insert" + raw}
    files = stage(entries(data), lambda f: io.BytesIO(data[f["id"]]), tmp_path, True)
    sizes = []
    for dedup in (True, False):
        path = tmp_path / str(dedup)
        ultra.write_ultra(files, path, 1 << 20, dedup)
        assert len(ultra.read_ultra(path)) == 2
        sizes.append(path.stat().st_size)
    assert sizes[0] < sizes[1] * 0.8


@pytest.mark.parametrize("name", ["../escape", "/root", "bad\\path", "okay"])
def test_no_partial_files(tmp_path, name):
    path = tmp_path / "bad"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(
            "manifest.json",
            json.dumps(
                dict(version=1, files=[dict(path=name, kind="raw", chunks=[], sha="wrong")])
            ),
        )
    with pytest.raises(ValueError):
        ultra.read_ultra(path, tmp_path / "dest")
    assert list(tmp_path.iterdir()) == [path]


def test_zip(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for i in range(12):
            z.writestr(str(i), random.Random(i).randbytes(8000).hex())
    data = {"test.docx": buf.getvalue()}
    files = stage(entries(data), lambda f: io.BytesIO(buf.getvalue()), tmp_path, True)
    path = tmp_path / "test.gda"
    ultra.write_ultra(files, path, 1 << 20, True)
    with zipfile.ZipFile(path) as z:
        assert json.loads(z.read("manifest.json"))["files"][0]["kind"] == "zip"
    ultra.read_ultra(path, tmp_path / "out")
    assert (tmp_path / "out/test.docx").read_bytes() == buf.getvalue()


def test_group_versions():
    files = entries({"2023/report1.csv": b"", "2023/users.csv": b"", "2024/report2.csv": b""})
    assert order_files(files) == [files[0], files[2], files[1]]


def test_delete_refused(monkeypatch):
    service = MagicMock()
    service.files().get().execute.return_value = {"parents": ["root"]}
    monkeypatch.setattr(cli, "get_credentials", MagicMock())
    monkeypatch.setattr(cli, "get_drive_service", lambda creds: service)
    monkeypatch.setattr(
        sys, "argv", ["gdarch", "--folder-id", "id", "--credentials", "c", "--delete-folder"]
    )
    service.files().list().execute.return_value = {
        "files": [dict(name="skipped", mimeType="text/plain")]
    }
    with pytest.raises(ValueError, match="Missing size"):
        cli.main()
    service.files().delete.assert_not_called()


def test_jpeg_fallback(tmp_path, monkeypatch):
    raw = random.Random(1).randbytes(8192)
    f = stage(entries({"photo.jpg": raw}), lambda f: io.BytesIO(raw), tmp_path, True)[0]
    monkeypatch.setattr(ultra.shutil, "which", lambda name: None)
    assert ultra.transform(f, 1 << 20) is None
    monkeypatch.setattr(ultra.shutil, "which", lambda name: name)
    monkeypatch.setattr(ultra, "jpeg", lambda data, restore: b"wrong")
    assert ultra.transform(f, 1 << 20) is None
    monkeypatch.setattr(ultra, "jpeg", lambda data, restore: raw if restore else b"tiny")
    assert ultra.transform(f, 1 << 20) == ("jxl", b"tiny")


def test_failed_stage(tmp_path):
    files = entries({"a": b"abc"})
    for body in (b"a", b"xyz"):
        with pytest.raises(ValueError):
            stage(files, lambda f: io.BytesIO(body), tmp_path, True)
    with pytest.raises(OSError):
        stage(files, lambda f: None, tmp_path, True)
