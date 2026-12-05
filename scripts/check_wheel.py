"""Build the release artifacts and check the wheel against the source modules."""

from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


def check_wheel(wheel: Path) -> None:
    required = {p.relative_to(SRC).as_posix() for p in (SRC / "verification_ledger").rglob("*.py")}
    required.add("verification_ledger/integrity.py")
    with ZipFile(wheel) as archive:
        missing = required.difference(archive.namelist())
    if missing:
        raise SystemExit("Wheel missing required modules: " + ", ".join(sorted(missing)))


if __name__ == "__main__":
    with TemporaryDirectory() as output:
        subprocess.run(["uv", "build", "--out-dir", output], cwd=ROOT, check=True)
        wheel, = Path(output).glob("*.whl")
        check_wheel(wheel)
