"""Regression tests for the dependency checks on the full checkout."""
import pytest

from scripts import check_panel_dependencies as audit


@pytest.mark.parametrize("line", ["extra>=1", "extra==1.*", "uvicorn[standard]==0.32.0"])
def test_open_versions_and_extras_fail(tmp_path, line):
    path = tmp_path / "requirements.txt"
    path.write_text(line, encoding="utf-8")
    with pytest.raises(ValueError, match="pin a single version"):
        audit.pins(path)


def test_unused_requirement_and_unlocked_dependency_fail():
    with pytest.raises(ValueError, match="Unused direct"):
        audit.check_direct({"unused": "1"}, {"fastapi"})
    with pytest.raises(ValueError, match="Unpinned"):
        audit.closure({"missing": "1"}, {})


def test_constraints_must_be_included(tmp_path):
    path = tmp_path / "requirements.txt"
    path.write_text("demo==1", encoding="utf-8")
    with pytest.raises(ValueError, match="missing"):
        audit.pins(path, ["-c constraints.txt"])


def test_image_rejects_test_packages_and_drift():
    expected = {"example-name": "1"}
    manifest = [{"name": "example_name", "version": "1"}]
    audit.check_image(manifest, expected)
    with pytest.raises(ValueError, match="pyyaml"):
        audit.check_image(manifest + [{"name": "PyYAML", "version": "6"}], expected)
    for invalid in ([], [{"name": "example_name", "version": "2"}]):
        with pytest.raises(ValueError, match="example-name"):
            audit.check_image(invalid, expected)
