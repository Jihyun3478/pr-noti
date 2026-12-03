"""Helpers for GitHub unified-diff patches: line mapping, file filtering, truncation."""

import re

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


def is_reviewable(path):
    """Return False for lockfiles, minified files, images, svg and generated files."""
    lowered = path.lower()
    parts = lowered.split("/")
    name = parts[-1]

    if name in _LOCKFILE_NAMES or name.endswith(".lock"):
        return False
    if ".min." in name:
        return False
    if name.endswith(_IMAGE_EXTENSIONS):
        return False
    if name.endswith(_GENERATED_SUFFIXES):
        return False
    if any(marker in name for marker in _GENERATED_MARKERS):
        return False
    if any(part in _GENERATED_DIRS for part in parts[:-1]):
        return False
    return True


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
