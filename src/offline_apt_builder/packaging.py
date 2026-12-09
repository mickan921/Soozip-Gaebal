"""Publish archives without exposing partial output as a finished bundle."""

import ctypes
import os
import sys
import shutil
import tempfile
from pathlib import Path

from .archive import inventory, parse_listing, run7
from .repository import sha256
from .models import BuildError

VERIFY_BATCH_BYTES = 128 * 1024**2


def publish_file(source: Path, destination: Path) -> None:
    """Atomic no-clobber rename on Ubuntu, including removable filesystems."""
    if sys.platform.startswith("linux"):
        libc = ctypes.CDLL(None, use_errno=True)
        rename = libc.renameat2
        rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        rename.restype = ctypes.c_int
        if rename(-100, os.fsencode(source), -100, os.fsencode(destination), 1):
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code), str(destination))
    else:
        # Development/test fallback. Production builds require Ubuntu/glibc.
        os.link(source, destination)
        source.unlink()


def verify_roundtrip(archive, root_name, expected, scratch):
    """Extract and compare every member, releasing each batch before the next."""
    entries = parse_listing(run7(["l", "-slt", "-p", "--", str(archive)]))
    members = {f"{root_name}/{path}": digest for path, digest in expected.items()}
    members[root_name] = "directory"
    if entries.keys() != members.keys() or any(
            directory != (members[name] == "directory") for name, (directory, _) in entries.items()):
        raise BuildError("Archive entries differ from the source inventory.")

    def verify_batch(names, size):
        if shutil.disk_usage(scratch).free < size:
            raise BuildError(f"Archive verification needs {size:,} temporary free bytes for this batch.")
        with tempfile.TemporaryDirectory(dir=scratch) as restored:
            run7(["x", "-y", "-spd", "-p", "-o" + restored, "--", str(archive), *names])
            actual = {name: digest for name, digest in inventory(Path(restored)).items() if digest != "directory"}
            if actual != {name: members[name] for name in names}:
                raise BuildError("Archive round-trip SHA-256 verification failed.")

    run7(["t", "-p", "--", str(archive)])
    batch = []
    batch_bytes = 0
    for name, (directory, size) in entries.items():
        if directory:
            continue
        if batch and (batch_bytes + size > VERIFY_BATCH_BYTES or len(batch) >= 256):
            verify_batch(batch, batch_bytes)
            batch = []
            batch_bytes = 0
        batch.append(name)
        batch_bytes += size
    if batch:
        verify_batch(batch, batch_bytes)


def package_bundle(bundle: Path, output: Path, name: str) -> tuple[Path, Path, str]:
    if not name.endswith(".7z"):
        raise ValueError("Bundle archives must use .7z")
    archive = output / name
    checksum = output / (name + ".sha256")
    if archive.exists() or checksum.exists():
        raise FileExistsError(f"Refusing to overwrite {archive}")
    fd, temporary = tempfile.mkstemp(prefix=".offline-apt-", suffix=".part", dir=output)
    os.close(fd)
    partial = Path(temporary)
    partial_sum = partial.with_suffix(".sha256.part")
    published = False
    try:
        partial.unlink()  # 7zz must create a new archive, not update an empty file.
        with tempfile.TemporaryDirectory(prefix="offline-apt-pack-") as temporary_root:
            staging = Path(temporary_root)
            root_name = 'offline-pip' if bundle.name == 'offline-pip' else 'offline-apt'
            before = inventory(bundle)
            # Give arbitrary input directories the canonical transport name.
            # 7-Zip follows this private alias; inventory rejects links inside the payload.
            (staging / root_name).symlink_to(bundle.resolve(), target_is_directory=True)
            run7(["a", "-t7z", "-m0=lzma2", "-mx=5", "-ms=off", str(partial), root_name], cwd=staging)
            verify_roundtrip(partial, root_name, before, staging)
        digest = sha256(partial)
        partial_sum.write_text(f"{digest}  {name}\n", encoding="utf-8")
        for path in (partial, partial_sum):
            with path.open("rb") as stream:
                os.fsync(stream.fileno())
        publish_file(partial, archive)
        published = True
        publish_file(partial_sum, checksum)
        return archive, checksum, digest
    except BaseException:
        if published:
            archive.unlink(missing_ok=True)
        raise
    finally:
        partial.unlink(missing_ok=True)
        partial_sum.unlink(missing_ok=True)
