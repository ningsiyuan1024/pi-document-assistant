"""Build the reviewed source ZIP and backend wheel from current workspace files."""
from __future__ import annotations

import argparse
import ast
from hashlib import sha256
import os
import re
from pathlib import Path, PurePosixPath
import subprocess
import sys
import tempfile
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED


ARCHIVE_PREFIX = "pi-work-agent"
MANIFEST_PATH = "tools/release-source-files.txt"
BLOCKED_DIRECTORIES = {
    ".git", ".next", ".pytest_cache", ".ruff_cache", ".venv", "__pycache__", "build", "dist",
    "department_files", "design_files", "node_modules", "uploads", "chroma_data",
}
BLOCKED_SUFFIXES = {".db", ".docx", ".pdf", ".pem", ".key", ".pyc", ".sqlite", ".whl", ".zip"}
WHEEL_ROOTS = ("app/", "evaluation/", "scripts/", "wenshu/")


def approved_sources(root):
    entries = (root / MANIFEST_PATH).read_text(encoding="utf-8").splitlines()
    selected = {}
    seen = set()
    for line in entries:
        name = line.strip()
        if not name or name.startswith("#"):
            continue
        path = PurePosixPath(name)
        if (path.is_absolute() or path.as_posix() != name or "\\" in name or ":" in name or
                {part.casefold() for part in path.parts} & ({".."} | BLOCKED_DIRECTORIES) or path.suffix.lower() in BLOCKED_SUFFIXES):
            raise ValueError(f"Unsafe release path: {name}")
        basename = path.name.casefold()
        if (basename.startswith(".env") and basename != ".env.example") or basename == "real_document_qa.json":
            raise ValueError(f"Non-public release path: {name}")
        if name.casefold() in seen:
            raise ValueError(f"Duplicate release path: {name}")
        seen.add(name.casefold())
        local = root
        for part in path.parts:
            local = local / part
            if local.is_symlink() or (hasattr(local, "is_junction") and local.is_junction()):
                raise ValueError(f"Linked release path: {name}")
        selected[name] = local.read_bytes()
    for required in (MANIFEST_PATH, "backend/pyproject.toml", "backend/app/__init__.py", "LICENSE"):
        if required not in selected:
            raise ValueError(f"Required release file is absent: {required}")
    return selected


def release_version(sources):
    tree = ast.parse(sources["backend/app/__init__.py"])
    for statement in tree.body:
        if isinstance(statement, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "__version__" for target in statement.targets
        ):
            version = ast.literal_eval(statement.value)
            if isinstance(version, str) and re.fullmatch(r"[0-9][0-9A-Za-z.+!_-]*", version):
                return version
            raise ValueError(f"Invalid backend package version: {version!r}")
    raise ValueError("Backend package version is missing")


def write_source_archive(sources, path):
    with ZipFile(path, "w", compression=ZIP_DEFLATED, compresslevel=9) as archive:
        for name, payload in sorted(sources.items()):
            entry = ZipInfo(f"{ARCHIVE_PREFIX}/{name}")
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, payload, compress_type=ZIP_DEFLATED, compresslevel=9)


def verify_wheel(sources, wheel):
    package_name, version, _ = wheel.name.split("-", 2)
    distribution = f"{package_name}-{version}.dist-info/"
    metadata = {"METADATA", "RECORD", "WHEEL", "entry_points.txt", "licenses/LICENSE", "top_level.txt"}
    with ZipFile(wheel) as archive:
        names = {name for name in archive.namelist() if not name.endswith("/")}
        for name in names:
            if name.startswith(distribution) and name[len(distribution):] in metadata:
                continue
            if not name.startswith(WHEEL_ROOTS) or archive.read(name) != sources.get(f"backend/{name}"):
                raise ValueError(f"Wheel entry is outside or differs from the reviewed source: {name}")
        required = {
            f"{distribution}METADATA", f"{distribution}licenses/LICENSE", "app/__init__.py",
            "wenshu/__init__.py", "scripts/reader.html", "evaluation/document_chat/cases.json",
            "evaluation/manuals/Demo-A10.html",
        }
        if missing := required - names:
            raise ValueError(f"Wheel is missing required files: {', '.join(sorted(missing))}")
        if archive.read(f"{distribution}licenses/LICENSE") != sources["backend/LICENSE"]:
            raise ValueError("Wheel license differs from the reviewed source")


def checksum_file(path, files):
    lines = [f"{sha256(payload).hexdigest()}  {name}\n" for name, payload in sorted(files.items())]
    path.write_bytes("".join(lines).encode("utf-8"))


def build_release(root, destination):
    if destination.exists():
        raise FileExistsError(f"Release destination already exists: {destination}")
    sources = approved_sources(root)
    version = release_version(sources)
    with tempfile.TemporaryDirectory(prefix=".release-build-", dir=destination.parent) as work:
        stage = Path(work)
        output = stage / "output"
        output.mkdir()
        source_archive = output / f"pi-work-agent-{version}-source.zip"
        write_source_archive(sources, source_archive)

        with ZipFile(source_archive) as archive:
            archive.extractall(stage)
        backend = stage / ARCHIVE_PREFIX / "backend"
        env = {**os.environ, "SOURCE_DATE_EPOCH": os.environ.get("SOURCE_DATE_EPOCH", "315532800")}
        subprocess.run(
            [sys.executable, "-m", "pip", "--disable-pip-version-check", "wheel", "--no-index",
             "--no-deps", "--no-build-isolation", "--wheel-dir", str(output), str(backend)],
            check=True, env=env, cwd=stage,
        )
        wheel, = output.glob(f"wenshu_backend-{version}-*.whl")
        verify_wheel(sources, wheel)
        checksum_file(output / "SOURCE-MANIFEST.sha256", {
            f"{ARCHIVE_PREFIX}/{name}": payload for name, payload in sources.items()
        })
        checksum_file(output / "SHA256SUMS.txt", {file.name: file.read_bytes() for file in output.iterdir()})
        if destination.exists():
            raise FileExistsError(f"Release destination already exists: {destination}")
        output.rename(destination)
    print(f"Built {version} with {len(sources)} reviewed source files in {destination}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="new output directory under an existing parent")
    args = parser.parse_args()
    build_release(Path(__file__).resolve().parents[1], args.output.resolve())


if __name__ == "__main__":
    main()
