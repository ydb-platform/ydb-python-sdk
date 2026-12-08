import subprocess
import sys
from pathlib import Path

from packaging.version import Version


def write_index(releases: Path, index: Path):
    paths = sorted(releases.glob("*.md"), key=lambda path: Version(path.stem), reverse=True)
    links = [f"* [{path.stem}]({path.relative_to(index.parent).as_posix()})" for path in paths]
    index.write_text("# Changelog\n\n" + "\n".join(links) + "\n", encoding="utf-8")


def build_release_notes(version: str):
    releases = Path("changelog")
    notes = releases / f"{version}.md"
    if notes.exists():
        raise SystemExit(f"Release notes already exist for {version}")

    subprocess.run(["towncrier", "build", "--yes", "--version", version], check=True)
    if not any(line.startswith("* ") and line[2:].strip() for line in notes.read_text(encoding="utf-8").splitlines()):
        raise SystemExit("No pending changelog entries")

    write_index(releases, Path("CHANGELOG.md"))


if __name__ == "__main__":
    build_release_notes(sys.argv[1])
