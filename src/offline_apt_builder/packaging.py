"""Publish archives without exposing partial output as a finished bundle."""

from contextlib import contextmanager, ExitStack
import ctypes
import os
import shutil
import sys
import tempfile
from pathlib import Path

from .archive import parse_listing, run7
from .models import BuildError
from .repository import inventory, sha256

VERIFY_BATCH_BYTES = 128 * 1024**2
STORED_EXTENSIONS = ('.deb', '.whl')


def check_output_space(bundle: Path, output: Path, hashes: dict[str, str]) -> None:
    """Allow for the metadata archive while 7-Zip writes its replacement."""
    payload = metadata = 0
    for name, digest in hashes.items():
        if digest == 'directory':
            continue
        size = (bundle / name).stat().st_size
        if name.endswith(STORED_EXTENSIONS):
            payload += size
        else:
            metadata += size
    required = payload + metadata * (2 if payload else 1) + 64 * 1024**2
    if shutil.disk_usage(output).free < required:
        raise BuildError(f"Output filesystem needs approximately {required:,} free bytes to publish the archive safely.")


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


@contextmanager
def _guard_publication(source: Path, destination: Path):
    """Keep the original file open so rollback can recognize it after a rename."""
    with source.open("rb") as stream:
        os.fsync(stream.fileno())
        try:
            yield
        except BaseException:
            # Cancellation may arrive after renameat2 succeeds but before
            # publish_file returns. Never unlink another writer's replacement.
            try:
                if os.path.samestat(destination.lstat(), os.fstat(stream.fileno())):
                    destination.unlink()
            except FileNotFoundError:
                pass
            raise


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


def package_bundle(bundle: Path, output: Path, name: str, *, hashes=None, progress=None,
                   on_published=None) -> tuple[Path, Path, str]:
    """Publish both files, rolling back if the caller cannot finish its report."""
    if not name.endswith(".7z"):
        raise ValueError("Bundle archives must use .7z")
    archive = output / name
    checksum = output / (name + ".sha256")
    if archive.exists() or checksum.exists():
        raise FileExistsError(f"Refusing to overwrite {archive}")

    def event(stage, message):
        if progress:
            progress(stage, message)

    if hashes is None:
        event("inventory", "Checking files and calculating SHA-256 hashes.")
        hashes = inventory(bundle)
    check_output_space(bundle, output, hashes)
    root_name = 'offline-pip' if bundle.name == 'offline-pip' else 'offline-apt'
    payload = [f"{root_name}/{path}" for path, digest in hashes.items()
               if digest != 'directory' and path.endswith(STORED_EXTENSIONS)]
    # The second 7z command updates via a temporary file. Keep both versions
    # beside the destination for atomic publication and cleanup on cancellation.
    with (ExitStack() as publication,
          tempfile.TemporaryDirectory(prefix=".soozip-", dir=output.resolve()) as pending):
        partial = Path(pending) / "bundle.part"
        partial_sum = Path(pending) / "checksum.part"
        with tempfile.TemporaryDirectory(prefix="offline-apt-pack-") as temporary_root:
            staging = Path(temporary_root)
            (staging / root_name).symlink_to(bundle.resolve(), target_is_directory=True)
            event("archive", "Compressing metadata and storing package files in 7z.")
            common = ["a", "-t7z", "-ms=off", "-scsUTF-8"]
            exclude = []
            if payload:
                members = staging / "packages.txt"
                members.write_text("\n".join(payload) + "\n", encoding="utf-8")
                exclude = ["-x@" + str(members)]
            run7([*common, "-m0=lzma2", "-mx=1", *exclude, str(partial), root_name], cwd=staging)
            if payload:
                run7([*common, "-mx=0", str(partial), "@" + str(members)], cwd=staging)
            event("verify", "Testing the archive and verifying extracted files against SHA-256.")
            verify_roundtrip(partial, root_name, hashes, staging)
        event("finalize", "Calculating the archive checksum and saving both files.")
        digest = sha256(partial)
        partial_sum.write_text(f"{digest}  {name}\n", encoding="utf-8")
        publication.enter_context(_guard_publication(partial, archive))
        publication.enter_context(_guard_publication(partial_sum, checksum))
        publish_file(partial, archive)
        publish_file(partial_sum, checksum)
        if on_published is not None:
            on_published(archive, checksum, digest)
        return archive, checksum, digest
