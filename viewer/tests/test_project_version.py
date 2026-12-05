import subprocess
import tomllib
from pathlib import Path

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[2]


class ProjectVersionTests(SimpleTestCase):
    def test_pyproject_version_matches_latest_changelog_release(self):
        # The release tags, GitHub/GitLab releases and Docker image tag all come from the latest `## [X.Y.Z]` heading
        # in CHANGELOG.md (read by the same script CI uses). When releasing, bump `version` in pyproject.toml to
        # match and run `uv lock` in the same commit.
        changelog_version = subprocess.run(
            ["sh", str(ROOT / ".ci" / "changelog-release.sh"), "version"],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        with open(ROOT / "pyproject.toml", "rb") as f:
            pyproject_version = tomllib.load(f)["project"]["version"]
        self.assertEqual(
            pyproject_version,
            changelog_version,
            "pyproject.toml [project] version doesn't match the latest released version in CHANGELOG.md",
        )
