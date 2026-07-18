from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path


DEFAULT_MAX_FILE_BYTES = 50_000
DEFAULT_MAX_FILES = 200
DEFAULT_MAX_TOTAL_BYTES = 1_000_000

_EXCLUDED_DIRECTORIES = frozenset(
    {
        ".aws",
        ".cache",
        ".git",
        ".gnupg",
        ".hg",
        ".mypy_cache",
        ".next",
        ".nox",
        ".nuxt",
        ".pytest_cache",
        ".ruff_cache",
        ".ssh",
        ".svn",
        ".tox",
        ".venv",
        "__pycache__",
        "build",
        "cache",
        "coverage",
        "dist",
        "node_modules",
        "out",
        "target",
        "venv",
    }
)
_EXCLUDED_FILENAMES = frozenset(
    {
        ".git",
        ".git-credentials",
        ".netrc",
        ".npmrc",
        ".pypirc",
        "auth.json",
        "credentials",
        "credentials.json",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
        "id_rsa",
        "secret.json",
        "secrets.json",
        "service-account.json",
        "service_account.json",
        "token.json",
    }
)
_EXCLUDED_SUFFIXES = frozenset(
    {
        ".cer",
        ".crt",
        ".der",
        ".jks",
        ".key",
        ".keystore",
        ".p12",
        ".pem",
        ".pfx",
        ".pkcs12",
    }
)


class PromptFilePolicyError(RuntimeError):
    """A repository cannot be represented by the bounded prompt-file policy."""


@dataclass(frozen=True, slots=True)
class PromptFilePolicy:
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES
    max_files: int = DEFAULT_MAX_FILES
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES

    def __post_init__(self) -> None:
        if self.max_file_bytes <= 0 or self.max_files <= 0 or self.max_total_bytes <= 0:
            raise ValueError("prompt-file limits must be positive")


def collect_prompt_files(
    repo: Path,
    policy: PromptFilePolicy | None = None,
) -> dict[str, str]:
    """Return a deterministic, secret-filtered, bounded UTF-8 repository snapshot.

    Excluded paths are never read. Any symlink, filesystem read error, non-regular
    candidate, non-UTF-8 candidate, or configured limit violation fails closed.
    Error messages contain only repository-relative paths and never file content.
    """

    policy = policy or PromptFilePolicy()
    if repo.is_symlink():
        raise PromptFilePolicyError("repository root must not be a symlink")
    try:
        root = repo.resolve(strict=True)
    except OSError as exc:
        raise PromptFilePolicyError("repository root cannot be resolved") from exc
    if not root.is_dir():
        raise PromptFilePolicyError("repository root is not a directory")

    candidates: list[tuple[str, Path]] = []
    _enumerate_candidates(root, root, candidates)
    candidates.sort(key=lambda item: item[0])

    if len(candidates) > policy.max_files:
        raise PromptFilePolicyError(
            f"prompt file count exceeds limit ({len(candidates)} > {policy.max_files})"
        )

    files: dict[str, str] = {}
    total_bytes = 0
    for relative, path in candidates:
        content = _read_candidate(path, relative, policy.max_file_bytes)
        total_bytes += len(content)
        if total_bytes > policy.max_total_bytes:
            raise PromptFilePolicyError(
                f"prompt file bytes exceed limit ({total_bytes} > {policy.max_total_bytes})"
            )
        try:
            files[relative] = content.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PromptFilePolicyError(f"prompt file is not UTF-8: {relative}") from exc
    return files


def _enumerate_candidates(
    root: Path,
    directory: Path,
    candidates: list[tuple[str, Path]],
) -> None:
    try:
        entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
    except OSError as exc:
        relative = _relative_display(root, directory)
        raise PromptFilePolicyError(f"cannot enumerate repository directory: {relative}") from exc

    for entry in entries:
        path = Path(entry.path)
        relative = path.relative_to(root).as_posix()
        try:
            if entry.is_symlink():
                raise PromptFilePolicyError(f"repository contains symlink: {relative}")
            if entry.is_dir(follow_symlinks=False):
                if entry.name.casefold() not in _EXCLUDED_DIRECTORIES:
                    _enumerate_candidates(root, path, candidates)
                continue
            if not entry.is_file(follow_symlinks=False):
                raise PromptFilePolicyError(f"repository contains non-regular entry: {relative}")
        except OSError as exc:
            raise PromptFilePolicyError(f"cannot inspect repository entry: {relative}") from exc
        if not _is_excluded_file(entry.name):
            candidates.append((relative, path))


def _is_excluded_file(filename: str) -> bool:
    name = filename.casefold()
    return (
        name == ".env"
        or name.startswith(".env.")
        or name.endswith(".env")
        or name in _EXCLUDED_FILENAMES
        or any(name.endswith(suffix) for suffix in _EXCLUDED_SUFFIXES)
    )


def _read_candidate(path: Path, relative: str, max_bytes: int) -> bytes:
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise PromptFilePolicyError(f"cannot open prompt file: {relative}") from exc
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise PromptFilePolicyError(f"prompt file is not regular: {relative}")
        if metadata.st_size > max_bytes:
            raise PromptFilePolicyError(
                f"prompt file exceeds size limit: {relative} ({metadata.st_size} > {max_bytes})"
            )
        content = bytearray()
        while chunk := os.read(descriptor, min(64 * 1024, max_bytes + 1 - len(content))):
            content.extend(chunk)
            if len(content) > max_bytes:
                raise PromptFilePolicyError(
                    f"prompt file exceeds size limit while reading: {relative}"
                )
        return bytes(content)
    except OSError as exc:
        raise PromptFilePolicyError(f"cannot read prompt file: {relative}") from exc
    finally:
        os.close(descriptor)


def _relative_display(root: Path, path: Path) -> str:
    relative = path.relative_to(root).as_posix()
    return relative or "."
