"""Helpers for GitHub unified-diff patches: line mapping, file filtering, truncation."""

import re
import sys

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

_LOCKFILE_NAMES = {
    "package-lock.json",
    "npm-shrinkwrap.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "bun.lockb",
    "poetry.lock",
    "pipfile.lock",
    "uv.lock",
    "gemfile.lock",
    "cargo.lock",
    "composer.lock",
    "go.sum",
    "gradle.lockfile",
    "mix.lock",
    "pubspec.lock",
    "podfile.lock",
    "packages.lock.json",
}
_IMAGE_EXTENSIONS = (
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".tif", ".tiff", ".svg",
)
_SOURCEMAP_SUFFIXES = (".map",)
_BINARY_EXTENSIONS = (
    ".jar", ".war", ".class", ".zip", ".gz", ".tgz", ".tar", ".7z", ".rar", ".pdf",
    ".woff", ".woff2", ".ttf", ".otf", ".eot", ".mp3", ".mp4", ".mov", ".avi", ".exe",
    ".dll", ".so", ".dylib", ".bin", ".dat", ".db", ".sqlite", ".keystore", ".jks",
)
_SNAPSHOT_SUFFIXES = (".snap",)
_SNAPSHOT_DIRS = {"__snapshots__"}
_GENERATED_SUFFIXES = (".pb.go", "_pb2.py", "_pb2_grpc.py", ".pb.cc", ".pb.h")
_GENERATED_MARKERS = (".generated.", "_generated.", ".gen.")
_GENERATED_DIRS = {"node_modules", "dist", "generated", "__generated__"}

_TRUNCATED_MARK = "\n... [truncated]"
_OMITTED_NOTE = "\n[{n} more file(s) omitted]"
_NOTE_RESERVE = 48
_MIN_USEFUL_PATCH_CHARS = 200


def parse_patch(patch):
    """Parse one file's unified-diff patch (as returned by the GitHub files API).

    Returns {"added_lines": set[int], "hunks": [(start, end), ...]} using
    line numbers of the new file (the RIGHT side of a review comment).

    - added_lines: RIGHT-side numbers of '+' lines.
    - hunks: inclusive (start, end) RIGHT-side range of each hunk. A
      deletion-only hunk has no RIGHT lines, so it is reported as the single
      line where the deleted text used to sit: (n, n) with n = the line that
      now follows the deletion.
    """
    added = set()
    hunks = []
    if not patch:
        return {"added_lines": added, "hunks": hunks}

    lines = patch.split("\n")
    if lines and lines[-1] == "":
        lines.pop()

    new_line = None  # next RIGHT-side line number inside a hunk
    for line in lines:
        header = _HUNK_RE.match(line)
        if header:
            start = int(header.group(3))
            count = 1 if header.group(4) is None else int(header.group(4))
            if count == 0:
                hunks.append((start + 1, start + 1))
            else:
                hunks.append((start, start + count - 1))
            new_line = start
            continue
        if new_line is None or line.startswith("\\"):
            continue  # before the first hunk, or "\ No newline at end of file"
        if line.startswith("+"):
            added.add(new_line)
            new_line += 1
        elif line.startswith("-"):
            continue  # exists only on the LEFT side
        else:
            new_line += 1  # context line
    return {"added_lines": added, "hunks": hunks}


def exclusion_reason(path):
    """Why a file must not be sent to the LLM, or None. One of:
    lockfile, minified, image, binary, generated, snapshot.
    """
    lowered = path.lower()
    parts = lowered.split("/")
    name = parts[-1]

    if name in _LOCKFILE_NAMES or name.endswith(".lock"):
        return "lockfile"
    if ".min." in name or name.endswith(_SOURCEMAP_SUFFIXES):
        return "minified"
    if name.endswith(_IMAGE_EXTENSIONS):
        return "image"
    if name.endswith(_BINARY_EXTENSIONS):
        return "binary"
    if name.endswith(_GENERATED_SUFFIXES) or any(m in name for m in _GENERATED_MARKERS):
        return "generated"
    if any(part in _GENERATED_DIRS for part in parts[:-1]):
        return "generated"
    if name.endswith(_SNAPSHOT_SUFFIXES) or any(part in _SNAPSHOT_DIRS for part in parts[:-1]):
        return "snapshot"
    return None


def is_reviewable(path):
    """Return False for lockfiles, minified, binary, image, snapshot and generated files."""
    return exclusion_reason(path) is None


_DOC_EXTENSIONS = (".md", ".mdx", ".txt", ".rst", ".adoc")
_CONFIG_EXTENSIONS = (
    ".yml", ".yaml", ".json", ".toml", ".ini", ".cfg", ".conf", ".properties",
)
_DOC_CONFIG_NAMES = {
    "license", "licence", "notice", "codeowners", ".gitignore", ".gitattributes",
    ".editorconfig", ".dockerignore", ".env.example",
}
_DOC_CONFIG_DIRS = {"docs", "doc", ".github"}


def is_docs_or_config(path):
    """True for documentation and plain configuration files (no executable logic).

    XML and SQL are deliberately not listed: MyBatis mappers and migrations are code.
    """
    lowered = path.lower()
    parts = lowered.split("/")
    name = parts[-1]
    if name in _DOC_CONFIG_NAMES:
        return True
    if any(part in _DOC_CONFIG_DIRS for part in parts[:-1]):
        return True
    return name.endswith(_DOC_EXTENSIONS) or name.endswith(_CONFIG_EXTENSIONS)


def docs_or_config_only(files):
    """True when the PR changes files, every one of them docs/config or LLM-excluded, and
    at least one is docs/config (a lockfile-only PR is not 'docs')."""
    names = [entry.get("filename", "") for entry in files]
    if not names:
        return False
    flags = [is_docs_or_config(name) for name in names]
    return any(flags) and all(
        flag or exclusion_reason(name) is not None for flag, name in zip(flags, names))


def filter_for_llm(files, tag="diffparse"):
    """Split GitHub files-API entries into those the LLM may see and the rest.

    Logs how many files were excluded (and why) to stderr; paths are not logged.
    Returns the kept entries in their original order.
    """
    kept = []
    excluded = {}
    for entry in files:
        reason = exclusion_reason(entry.get("filename", ""))
        if reason is None:
            kept.append(entry)
        else:
            excluded[reason] = excluded.get(reason, 0) + 1
    if excluded:
        detail = ", ".join("{}={}".format(k, excluded[k]) for k in sorted(excluded))
        print("[{}] excluded {} of {} file(s) from LLM input ({})".format(
            tag, sum(excluded.values()), len(files), detail), file=sys.stderr)
    return kept


def truncate_for_llm(files, max_chars):
    """Render file patches as one prompt string no longer than max_chars.

    files: GitHub files-API entries (filename, status, additions, deletions, patch),
    already filtered with is_reviewable. A single file may use at most half of
    the budget so one huge file cannot crowd out the rest. Files that do not
    fit are listed in a trailing note.
    """
    if max_chars <= 0:
        return ""
    budget = max_chars - _NOTE_RESERVE if max_chars > _NOTE_RESERVE * 4 else max_chars
    per_file_cap = max(max_chars // 2, 1)

    parts = []
    used = 0
    omitted = 0
    for index, entry in enumerate(files):
        header = "### {} ({}, +{} -{})\n".format(
            entry.get("filename", "?"),
            entry.get("status", "modified"),
            entry.get("additions", 0),
            entry.get("deletions", 0),
        )
        patch = entry.get("patch") or "(no textual patch)"
        block = header + patch + "\n"

        cap = min(per_file_cap, budget - used)
        if len(block) > cap:
            keep = cap - len(header) - len(_TRUNCATED_MARK) - 1
            if keep < _MIN_USEFUL_PATCH_CHARS:
                omitted = len(files) - index
                break
            block = header + patch[:keep] + _TRUNCATED_MARK + "\n"
        parts.append(block)
        used += len(block)

    result = "".join(parts)
    if omitted:
        note = _OMITTED_NOTE.format(n=omitted)
        if len(result) + len(note) <= max_chars:
            result += note
    return result
