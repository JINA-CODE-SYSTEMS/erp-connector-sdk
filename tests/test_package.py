"""The package as a consumer gets it, and the gate that stands in for CI.

* the built wheel imports outside this repository's tree;
* the version in ``pyproject.toml`` is the installed version and the tag;
* there are no Actions workflows, so ``hooks/pre-push`` is the gate, and it
  refuses a tree whose lint, import contract or tests fail;
* no file carries a word the clean-copy publish refuses.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import tomllib
from importlib import metadata
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
VERSION = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]

#: Set in the environment of a hook this module starts, so the hook's own test run
#: does not start the hook again.
INNER = "SDK_PRE_PUSH_INNER"


def _run(*args: str, cwd: Path, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, check=False)  # noqa: S603


def _tracked_or_new() -> list[str]:
    """Every file git tracks or would track: the tree a push carries."""
    out = _run("git", "ls-files", "--cached", "--others", "--exclude-standard", cwd=REPO_ROOT)
    assert out.returncode == 0, out.stderr
    return [line for line in out.stdout.splitlines() if line and (REPO_ROOT / line).is_file()]


_PROBE = """
import importlib, json, pkgutil, sys
import erp_connector_sdk
names = sorted(
    info.name for info in pkgutil.walk_packages(erp_connector_sdk.__path__, "erp_connector_sdk.")
)
for name in names:
    importlib.import_module(name)
print(json.dumps({"file": erp_connector_sdk.__file__, "modules": names}))
"""


def test_package_declares_its_types():
    """PEP 561: the package says it carries its own types, so a host's type checker holds the host to them.

    Without the marker mypy treats an installed package as untyped. A host that installs the SDK
    then stops checking how it calls the contract, and says nothing about having stopped.
    """
    marker = REPO_ROOT / "erp_connector_sdk" / "py.typed"
    assert marker.is_file(), "erp_connector_sdk/py.typed is missing"
    assert marker.read_text(encoding="utf-8").strip() in ("", "partial")
    assert "erp_connector_sdk/py.typed" in _tracked_or_new(), "the marker is ignored by git, so no tag carries it"


@pytest.mark.skipif(bool(os.environ.get(INNER)), reason="run by the hook test's own hook; the outer run covers it")
def test_wheel_installs_and_imports_alone(tmp_path: Path):
    """The wheel holds every module, and each imports from an environment that is not this tree."""
    dist = tmp_path / "dist"
    built = _run(sys.executable, "-m", "build", "--wheel", "--no-isolation", "--outdir", str(dist), cwd=REPO_ROOT)
    assert built.returncode == 0, built.stdout[-2000:] + built.stderr[-2000:]
    (wheel,) = dist.glob("erp_connector_sdk-*.whl")
    assert wheel.name == f"erp_connector_sdk-{VERSION}-py3-none-any.whl"

    # An empty environment: the wheel alone is installed into it. Its third-party
    # dependencies are lent from this environment by a .pth file, so the test needs
    # no network; nothing of this repository's tree is on its path.
    venv = tmp_path / "venv"
    assert _run(sys.executable, "-m", "venv", "--without-pip", str(venv), cwd=tmp_path).returncode == 0
    python = venv / "bin" / "python"
    site = Path(
        _run(
            str(python), "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])", cwd=tmp_path
        ).stdout.strip()
    )
    installed = _run(
        sys.executable, "-m", "pip", "install", "--quiet", "--no-deps", "--target", str(site), str(wheel), cwd=tmp_path
    )
    if installed.returncode != 0:  # an environment built by uv has no pip: unpack the wheel, which is what pip does
        shutil.unpack_archive(wheel, site, format="zip")
    lent = Path(sysconfig.get_paths()["purelib"])
    editable = [p.name for p in lent.iterdir() if "erp_connector_sdk" in p.name and p.suffix in (".pth", ".py")]
    (site / "lent_dependencies.pth").write_text(f"{lent}\n", encoding="utf-8")

    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "DJANGO_SETTINGS_MODULE")}
    probe = _run(
        str(python),
        "-S",
        "-c",
        "import site, sys; site.addsitedir(sys.argv[1]); exec(sys.argv[2])",
        str(site),
        _PROBE,
        cwd=tmp_path,
        env=env,
    )
    assert probe.returncode == 0, probe.stderr[-3000:]
    # The marker travels in the wheel: without it a type checker reads every name here as Any.
    assert (site / "erp_connector_sdk" / "py.typed").is_file(), "the wheel does not ship py.typed"
    result = json.loads(probe.stdout.strip().splitlines()[-1])
    assert Path(result["file"]).is_relative_to(site), f"imported from {result['file']}, not from the wheel ({editable})"
    in_tree = sorted(
        ".".join(p.relative_to(REPO_ROOT).with_suffix("").parts).removesuffix(".__init__")
        for p in (REPO_ROOT / "erp_connector_sdk").rglob("*.py")
    )
    assert set(result["modules"]) | {"erp_connector_sdk"} == set(in_tree), (
        "the wheel and the tree hold different modules"
    )
    assert len(result["modules"]) >= 25
    # Data the conformance gate reads at run time travels in the wheel too.
    assert (site / "erp_connector_sdk" / "conformance" / "fixture_manifest.schema.json").is_file()


def test_version_matches_the_tag():
    """One version: ``pyproject.toml``, the installed distribution and the tag on this commit."""
    assert re.fullmatch(r"\d+\.\d+\.\d+", VERSION), VERSION
    assert metadata.version("erp-connector-sdk") == VERSION

    tags_here = _run("git", "tag", "--points-at", "HEAD", cwd=REPO_ROOT).stdout.split()
    versions_here = [t for t in tags_here if t.startswith("v")]
    assert all(t == f"v{VERSION}" for t in versions_here), f"this commit is tagged {versions_here}, not v{VERSION}"

    # A tag is never moved: if v<version> exists it names this commit or an ancestor of it
    # whose pyproject said the same version.
    tagged = _run("git", "rev-parse", "--verify", "--quiet", f"refs/tags/v{VERSION}^{{commit}}", cwd=REPO_ROOT)
    if tagged.returncode == 0:
        at_tag = _run("git", "show", f"v{VERSION}:pyproject.toml", cwd=REPO_ROOT).stdout
        assert tomllib.loads(at_tag)["project"]["version"] == VERSION


def test_no_actions_workflows():
    assert not (REPO_ROOT / ".github" / "workflows").exists()
    assert not [f for f in _tracked_or_new() if f.startswith(".github/workflows/")]
    hook = REPO_ROOT / "hooks" / "pre-push"
    assert hook.is_file() and os.access(hook, os.X_OK), "the pre-push hook is the gate and must be executable"
    licence = (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
    assert licence.startswith("MIT License") and "Jina Code Systems" in licence, "the SDK is MIT, the owner's decision"
    assert tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["license"] == "MIT"


def _copy_of_the_tree(target: Path) -> Path:
    for relative in _tracked_or_new():
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / relative, destination)
    assert _run("git", "init", "-q", ".", cwd=target).returncode == 0
    return target


def _push_gate(tree: Path) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "SDK_PYTHON": sys.executable, INNER: "1"}
    return _run("sh", "hooks/pre-push", cwd=tree, env=env)


@pytest.mark.skipif(bool(os.environ.get(INNER)), reason="run by the hook this test starts; it must not start it again")
def test_pre_push_refuses_a_red_tree(tmp_path: Path):
    """The hook passes the tree as it is and refuses it with a lint error, a contract breach or a failing test."""
    green = _push_gate(_copy_of_the_tree(tmp_path / "green"))
    assert green.returncode == 0, green.stdout[-3000:] + green.stderr[-2000:]
    assert "pre-push: all green" in green.stdout

    breaks = {
        "lint": ("erp_connector_sdk/_broken_lint.py", "import os\n", "ruff check"),
        "contract": (
            "erp_connector_sdk/_broken_contract.py",
            '"""A breach."""\n\nimport django  # noqa: F401\n',
            "import contract",
        ),
        "test": ("tests/test_broken.py", "def test_broken():\n    assert 1 == 2\n", "tests"),
    }
    for name, (path, content, stage) in breaks.items():
        tree = _copy_of_the_tree(tmp_path / name)
        (tree / path).write_text(content, encoding="utf-8")
        refused = _push_gate(tree)
        assert refused.returncode != 0, f"the hook let a tree with a broken {name} through"
        assert "pre-push: all green" not in refused.stdout
        assert f"pre-push: {stage}" in refused.stdout, f"{name}: the hook never reached its {stage} step"


def test_no_file_carries_a_word_the_publish_refuses():
    """The clean copy's checks stop on two words anywhere in any file; only three places may hold them."""
    words = re.compile("|".join(("cla" + "ude", "anth" + "ropic")), re.IGNORECASE)
    allowed = (
        re.compile(r"(^|/)CLA" + "UDE" + r"\.md$"),
        re.compile(r"(^|/)\.cla" + "ude/"),
        re.compile(r"^tools/publish/"),
    )
    found = []
    for relative in _tracked_or_new():
        if any(rule.search(relative) for rule in allowed):
            continue
        if words.search(relative):
            found.append(f"{relative} (its path)")
            continue
        try:
            text = (REPO_ROOT / relative).read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if words.search(text):
            found.append(relative)
    assert not found, f"files the publish checks would stop on: {found}"
