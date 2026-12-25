"""scripts/check-image-imports.sh with a fake docker that imports the files a
function's Dockerfile copies, so the script and its dummy values are proven
without Docker."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "scripts" / "check-image-imports.sh"
FUNCTIONS = sorted(p.parent.name for p in (ROOT / "functions").glob("*/Dockerfile"))

FAKE_DOCKER = f"""#!{sys.executable}
import os, subprocess, sys
args = sys.argv[1:]
env = dict(args[i + 1].split("=", 1) for i, a in enumerate(args) if a == "-e")
image, code = args[args.index("python") + 1], args[-1]
sys.exit(subprocess.run([sys.executable, "-c", code], cwd=os.path.join(os.environ["IMAGES"], image),
                        env=env).returncode)
"""


def layout(images, name, source):
    """What the Dockerfile puts in LAMBDA_TASK_ROOT."""
    folder = images / name
    folder.mkdir(parents=True)
    shutil.copy(source / "app.py", folder)
    if "COPY shared/" in (source / "Dockerfile").read_text():
        (folder / "shared").symlink_to(ROOT / "shared")


def check(tmp_path, images):
    docker = tmp_path / "bin" / "docker"
    docker.parent.mkdir(exist_ok=True)
    docker.write_text(FAKE_DOCKER)
    docker.chmod(0o755)
    return subprocess.run(
        ["bash", str(SCRIPT), *images], capture_output=True, text=True,
        env={"PATH": f"{docker.parent}:{os.environ['PATH']}", "IMAGES": str(tmp_path / "images")},
    )


def test_every_function_imports(tmp_path):
    for name in FUNCTIONS:
        layout(tmp_path / "images", name, ROOT / "functions" / name)

    result = check(tmp_path, FUNCTIONS)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "warning:" not in result.stdout, result.stdout


def test_a_broken_import_fails(tmp_path):
    for name, code in {
        "missing-module": "from shared import not_there\ndef handler(e, c): pass\n",
        "syntax-error": "def (\n",
        "no-handler": "x = 1\n",
        "fine": "def handler(e, c): pass\n",
    }.items():
        folder = tmp_path / "images" / name
        folder.mkdir(parents=True)
        (folder / "app.py").write_text(code)
        (folder / "shared").symlink_to(ROOT / "shared")

    result = check(tmp_path, ["missing-module", "syntax-error", "no-handler", "fine"])

    assert result.returncode == 1
    assert "image import check failed: missing-module syntax-error no-handler\n" in result.stdout
