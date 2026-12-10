"""Stream directory archives and publish new trees without replacing existing paths.

The same code runs on the Linux controller and in the guest. Unpacking always
uses Python's data filter, and publication uses renameat2(RENAME_NOREPLACE).
"""

import argparse
import ctypes
from contextlib import contextmanager
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import sys
import tarfile
import tempfile
from types import SimpleNamespace


@contextmanager
def download_target(destination):
    """Publish only after successful receipt and close, including on Windows."""
    destination = Path(destination).resolve()
    target = tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".raft-", delete=False)
    temporary = Path(target.name)
    try:
        with target:
            yield target
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def publish(source, destination):
    if sys.platform == "linux":
        libc = ctypes.CDLL(None, use_errno=True)
        rename = libc.renameat2
        rename.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        rename.restype = ctypes.c_int
        if rename(-100, os.fsencode(source), -100, os.fsencode(destination), 1):
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code), str(destination))
        return
    if sys.platform == "darwin":
        libc = ctypes.CDLL(None, use_errno=True)
        renamex = libc.renamex_np
        renamex.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        renamex.restype = ctypes.c_int
        # RENAME_EXCL (0x4) fails with EEXIST rather than replacing destination.
        if renamex(os.fsencode(source), os.fsencode(destination), 4):
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code), str(destination))
        return
    if os.path.lexists(destination):
        raise FileExistsError("Recursive destination already exists: " + str(destination))
    os.rename(source, destination)


def safe_member(member, destination):
    if PurePosixPath(member.name).is_absolute():
        raise ValueError("Directory transfers reject absolute paths: " + member.name)
    if not (member.isfile() or member.isdir() or member.issym() or member.islnk()):
        raise ValueError("Directory transfers reject special files: " + member.name)
    return tarfile.data_filter(member, destination)


def pack_directory(source, stream, *, include=None):
    source = Path(source).resolve(strict=True)
    if not source.is_dir():
        raise ValueError("Recursive transfer source must be a directory")

    allowed = None
    if include is not None:
        allowed = {"."}
        for value in include:
            path = PurePosixPath(value)
            if path.is_absolute() or ".." in path.parts or ".git" in path.parts:
                raise ValueError("Invalid filtered upload path: " + value)
            allowed.add(str(path))
            allowed.update(str(parent) for parent in path.parents)

    with tarfile.open(fileobj=stream, mode="w|") as archive:
        if hasattr(os, "O_PATH") and Path("/proc/self/fd").is_dir():

            def add(parent, entry, name):
                if allowed is not None and str(PurePosixPath(name)) not in allowed:
                    return
                # O_PATH pins the entry without opening a device or following a link.
                # All metadata, reads and descent then use that held object.
                descriptor = os.open(entry, os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
                try:
                    metadata = os.fstat(descriptor)
                    if stat.S_ISLNK(metadata.st_mode):
                        member = tarfile.TarInfo(name)
                        member.type = tarfile.SYMTYPE
                        member.linkname = os.readlink("", dir_fd=descriptor)
                        safe_member(member, source)
                        archive.addfile(member)
                    elif stat.S_ISREG(metadata.st_mode) or stat.S_ISDIR(metadata.st_mode):
                        opened = SimpleNamespace(name=name, fileno=lambda: descriptor)
                        member = archive.gettarinfo(arcname=name, fileobj=opened)
                        safe_member(member, source)
                        if member.isfile():
                            # Reopening the pinned descriptor cannot follow a replacement
                            # pathname. Linux /proc is part of the guest/controller contract.
                            with open(f"/proc/self/fd/{descriptor}", "rb") as content:
                                archive.addfile(member, content)
                        else:
                            archive.addfile(member)
                        if member.isdir():
                            directory = os.open(
                                ".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=descriptor
                            )
                            try:
                                for child in sorted(os.listdir(directory)):
                                    add(directory, child, name + "/" + child)
                            finally:
                                os.close(directory)
                    else:
                        raise ValueError("Directory transfers reject special files: " + name)
                finally:
                    os.close(descriptor)

            add(None, source, ".")
        else:

            def add_portable(entry_path, name):
                if allowed is not None and str(PurePosixPath(name)) not in allowed:
                    return
                if hasattr(os.path, "isjunction") and os.path.isjunction(entry_path):
                    raise ValueError("Directory transfers reject junctions: " + name)
                metadata = os.lstat(entry_path)
                if stat.S_ISLNK(metadata.st_mode):
                    member = tarfile.TarInfo(name)
                    member.type = tarfile.SYMTYPE
                    member.linkname = os.readlink(entry_path)
                    safe_member(member, source)
                    archive.addfile(member)
                elif getattr(metadata, "st_reparse_tag", 0) == 0xA0000003:
                    raise ValueError("Directory transfers reject mount points: " + name)
                elif stat.S_ISREG(metadata.st_mode) or stat.S_ISDIR(metadata.st_mode):
                    if not entry_path.resolve(strict=True).is_relative_to(source):
                        raise ValueError("Directory transfer escaped source tree: " + name)
                    if stat.S_ISREG(metadata.st_mode):
                        flags = (
                            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
                        )
                        fd = os.open(entry_path, flags)
                        try:
                            opened_stat = os.fstat(fd)
                            if not stat.S_ISREG(opened_stat.st_mode):
                                raise ValueError(
                                    "Directory transfers reject special files: " + name
                                )
                            with os.fdopen(fd, "rb") as content:
                                fd = -1
                                member = archive.gettarinfo(arcname=name, fileobj=content)
                                safe_member(member, source)
                                archive.addfile(member, content)
                        finally:
                            if fd >= 0:
                                os.close(fd)
                    else:
                        member = archive.gettarinfo(name=str(entry_path), arcname=name)
                        safe_member(member, source)
                        archive.addfile(member)
                        for child in sorted(os.listdir(entry_path)):
                            add_portable(entry_path / child, name + "/" + child)
                else:
                    raise ValueError("Directory transfers reject special files: " + name)

            add_portable(source, ".")


class TransferReader:
    """Count physical bytes, including tar's read-ahead and trailing padding."""

    def __init__(self, stream):
        self.stream = stream
        self.bytes_read = 0

    def read(self, size=-1):
        chunk = self.stream.read(size)
        self.bytes_read += len(chunk)
        return chunk


def unpack_directory(stream, destination, expected_size):
    # Resolve the parent, never the final component: existing destination symlinks
    # must be rejected, not followed to a different publication path.
    destination = Path(destination).absolute()
    destination = destination.parent.resolve(strict=True) / destination.name
    if os.path.lexists(destination):
        raise FileExistsError("Recursive destination already exists: " + str(destination))
    staged = Path(tempfile.mkdtemp(dir=destination.parent, prefix=".raft-tree-"))
    try:
        reader = TransferReader(stream)
        with tarfile.open(fileobj=reader, mode="r|") as archive:
            archive.extractall(staged, filter=safe_member)
        # Tar accepts EOF between entries without a proper end marker. Drain the
        # stream and check the sender's size before making any tree visible.
        while reader.read(1024 * 1024):
            pass
        if reader.bytes_read != expected_size:
            raise ValueError("Directory archive size mismatch; transfer did not complete")
        publish(staged, destination)
    finally:
        if staged.exists():
            shutil.rmtree(staged)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("operation", choices=["pack", "unpack"])
    cli.add_argument("path")
    cli.add_argument("--size", type=int)
    args = cli.parse_args()
    if args.operation == "pack":
        pack_directory(args.path, sys.stdout.buffer)
    else:
        if args.size is None or args.size < 0:
            cli.error("Unpacking requires --size with the sender's archive byte count")
        unpack_directory(sys.stdin.buffer, args.path, args.size)


if __name__ == "__main__":
    main()
