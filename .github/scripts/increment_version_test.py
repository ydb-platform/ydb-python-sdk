import shutil
import subprocess
from pathlib import Path

import pytest

from .increment_version import VersionLine

@pytest.mark.parametrize(
    "source,inc_type,with_beta,result",
    [
        ("0.0.0", 'patch', False, "0.0.1"),
        ("0.0.1", 'patch', False, "0.0.2"),
        ("0.0.1b1", 'patch', False, "0.0.1"),
        ("0.0.0", 'patch', True, "0.0.1b1"),
        ("0.0.1", 'patch', True, "0.0.2b1"),
        ("0.0.2b1", 'patch', True, "0.0.2b2"),
        ("0.0.1", 'minor', False, "0.1.0"),
        ("0.0.1b1", 'minor', False, "0.1.0"),
        ("0.1.0b1", 'minor', False, "0.1.0"),
        ("0.1.0", 'minor', True, "0.2.0b1"),
        ("0.1.0b1", 'minor', True, "0.1.0b2"),
        ("0.1.1b1", 'minor', True, "0.2.0b1"),
        ("3.0.0b1", 'patch', True, "3.0.0b2"),
    ]
)
def test_increment_version(source, inc_type, with_beta, result):
    version = VersionLine("", source)
    version.increment(inc_type, with_beta)
    incremented = str(version)
    assert incremented == result


@pytest.mark.skipif(shutil.which("towncrier") is None, reason="requires the release toolchain")
@pytest.mark.parametrize("categories", [("feature",), ("bugfix",), ("bugfix", "feature")])
def test_towncrier_prepends_only_pending_notes(tmp_path, categories):
    root = Path(__file__).resolve().parents[2]
    fragments = tmp_path / "changelog.d"
    fragments.mkdir()
    shutil.copy(root / "pyproject.toml", tmp_path)
    shutil.copy(root / "changelog.d/template.md", fragments)
    entries = {"feature": ("Features", "Add topic metrics."), "bugfix": ("Bug fixes", "Fix topic reconnect.")}
    for category in categories:
        (fragments / f"123.{category}.md").write_text(entries[category][1] + "\n")
    history = "## 1.0.0 ##\n* Initial release.\n"
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(history)

    subprocess.run(["git", "init", "--quiet"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    command = ["towncrier", "build", "--version", "1.0.1"]
    draft = subprocess.check_output([*command, "--draft"], cwd=tmp_path, text=True)
    sections = [f"### {heading}\n\n* {text}" for key, (heading, text) in entries.items() if key in categories]
    assert draft.strip().splitlines()[0] == "## 1.0.1 ##"
    assert draft.split("\n", 1)[1].strip() == "\n\n".join(sections)
    subprocess.run([*command, "--yes"], cwd=tmp_path, check=True)
    assert changelog.read_text() == draft.rstrip() + "\n\n" + history
    assert list(fragments.iterdir()) == [fragments / "template.md"]
