"""Checks on the CI workflow itself. Text only, so there is no YAML dependency to pin."""
import re
from pathlib import Path

import pytest

WORKFLOWS = sorted((Path(__file__).resolve().parent.parent / ".github" / "workflows").glob("*.yml"))

SHA = re.compile(r"^[0-9a-f]{40}$")


def workflow_text():
    assert WORKFLOWS, "no workflow files found"
    return {f.name: f.read_text() for f in WORKFLOWS}


@pytest.mark.parametrize("name", [f.name for f in WORKFLOWS])
def test_every_action_is_pinned_to_a_commit(name):
    """A tag is a pointer its owner can move, so @v4 is whatever @v4 points at today."""
    text = workflow_text()[name]
    uses = re.findall(r"^\s*-?\s*uses:\s*(\S+)", text, re.M)
    assert uses, f"{name} uses no actions, which is unexpected"
    for ref in uses:
        _, _, version = ref.partition("@")
        assert SHA.match(version), f"{name}: {ref} is not pinned to a commit SHA"


@pytest.mark.parametrize("name", [f.name for f in WORKFLOWS])
def test_every_pin_says_which_version_it_is(name):
    """A bare SHA is unreadable, so each one carries the tag it came from in a comment."""
    for line in workflow_text()[name].splitlines():
        if re.match(r"^\s*-?\s*uses:", line):
            assert re.search(r"#\s*v?\d+\.\d+", line), f"{name}: no version comment on {line.strip()}"


@pytest.mark.parametrize("name", [f.name for f in WORKFLOWS])
def test_the_token_is_read_only(name):
    """Without a permissions block the jobs inherit the repository default, which on an
    older repository is write access the jobs here have no use for."""
    text = workflow_text()[name]
    assert re.search(r"^permissions:", text, re.M), f"{name} has no permissions block"
    assert re.search(r"^\s+contents:\s*read\s*$", text, re.M), f"{name} does not limit contents"
    assert not re.search(r":\s*write\s*$", text, re.M), f"{name} grants write somewhere"


@pytest.mark.parametrize("name", [f.name for f in WORKFLOWS])
def test_installs_are_pinned(name):
    """pip install checkov pulled a new release every run, so a release broke the build."""
    for line in workflow_text()[name].splitlines():
        match = re.search(r"pip install\s+(?!-r\b)(\S+)", line)
        if match:
            package = match.group(1)
            assert "==" in package, f"{name}: {package} is not pinned"
