"""Build MintWeir-setup.exe, the installer for one user of a Windows machine.

It holds everything in one file: Python, the locked dependencies and the proxy.
There is no package manager that could combine two, as there is on Linux. Run it
on Windows: ``uv run packaging/windows/build_installer.py --nsis PATH``, with the
path of makensis.exe.
"""

import argparse
import os
from pathlib import Path
import shutil
import sys
import tempfile

WINDOWS = Path(__file__).resolve().parent
sys.path.insert(0, str(WINDOWS.parent))

from build import FORBIDDEN, NAME, PYTHON, ROOT, application_version, run  # noqa: E402

SITE_PACKAGES = "Lib/site-packages"
INSTALLER = "MintWeir-setup.exe"

# Tells the installed app from other copies; see mintweir/proxy/windows_app.py.
MARKER = "mintweir-app"

# Below the program directory. Windows refuses more than 259 characters in all. The
# directory takes 62 with the longest user name, and up to 20 more in a domain.
LONGEST_PATH = 170

# Part of every Windows since 10. Its language version is old, but it needs no
# development tools.
COMPILER = r"Microsoft.NET\Framework64\v4.0.30319\csc.exe"

# Parts of Python that only serve development, or a graphical desktop, and the
# dependencies' commands, which name the build directory.
UNUSED = (
    "include",
    "libs",
    "tcl",
    "Scripts",
    "Lib/ensurepip",
    "Lib/idlelib",
    "Lib/test",
    "Lib/tkinter",
    "Lib/turtledemo",
    f"{SITE_PACKAGES}/pip",
)
UNUSED_PATTERNS = (
    "DLLs/_tkinter*",
    "DLLs/tcl*",
    "DLLs/tk*",
    f"{SITE_PACKAGES}/pip-*",
)


def stage(program: Path, work: Path) -> None:
    """Put Python, the locked dependencies and the proxy into one directory."""
    downloads = work / "python"
    run("uv", "python", "install", PYTHON, "--install-dir", downloads, "--no-bin")
    (installed,) = (
        path
        for path in downloads.glob(f"cpython-{PYTHON}-*")
        if path.is_dir() and not path.is_junction()
    )
    shutil.copytree(installed, program)

    requirements = work / "requirements.txt"
    run(
        *("uv", "export", "--quiet", "--locked", "--no-dev", "--no-emit-project"),
        *("--output-file", requirements),
    )
    install(program, "--require-hashes", "-r", requirements)

    run("uv", "build", "--quiet", "--wheel", "--out-dir", work / "dist")
    (wheel,) = (work / "dist").glob("*.whl")
    install(program, "--no-deps", wheel)

    for name in UNUSED:
        shutil.rmtree(program / name, ignore_errors=True)
    for pattern in UNUSED_PATTERNS:
        for path in program.glob(pattern):
            shutil.rmtree(path) if path.is_dir() else path.unlink()

    # uv records where it installed from, and when.
    for name in ("direct_url.json", "uv_cache.json"):
        for path in program.glob(f"{SITE_PACKAGES}/{NAME}-*/{name}"):
            path.unlink()


def install(program: Path, *arguments: str | Path) -> None:
    run(
        *("uv", "pip", "install", "--quiet", "--link-mode", "copy"),
        *("--break-system-packages", "--python", program / "python.exe"),
        *arguments,
    )


def compile_modules(program: Path) -> None:
    """Compile every module, so that the first start does not have to.

    Python replaces the name of the build directory in them when it loads them.
    "-s" leaves it out from the beginning.
    """
    for path in program.rglob("__pycache__"):
        shutil.rmtree(path)
    run(
        *(program / "python.exe", "-IB", "-m", "compileall", "-q", "-j", "0"),
        *("--invalidation-mode", "unchecked-hash", "-s", program, program / "Lib"),
    )


def build_launcher(program: Path, work: Path) -> None:
    """Compile mintweir.exe. It has a directory of its own, which goes on PATH."""
    (program / "bin").mkdir()
    version = work / "version.cs"
    version.write_text(
        f'[assembly: System.Reflection.AssemblyVersion("{application_version()}.0")]\n',
        encoding="ascii",
    )
    run(
        *(Path(os.environ["WINDIR"]) / COMPILER, "/nologo", "/optimize+"),
        *("/warnaserror+", "/platform:x64", f"/out:{program / 'bin' / NAME}.exe"),
        *(WINDOWS / "launcher.cs", version),
    )


def check_payload(program: Path) -> None:
    """Refuse to ship what must not, or could not, be installed."""
    packages = program / SITE_PACKAGES
    found = [path for name in FORBIDDEN for path in packages.glob(f"{name}*")]
    if (packages / "litellm" / "enterprise").exists():
        found.append(packages / "litellm" / "enterprise")
    if found:
        raise SystemExit(f"{found[0].name} must not be distributed.")

    longest = max(
        (str(path.relative_to(program)) for path in program.rglob("*")), key=len
    )
    if len(longest) > LONGEST_PATH:
        raise SystemExit(f"{longest} has {len(longest)} characters.")


def refuse_build_paths(program: Path, work: Path) -> None:
    """Fail rather than distribute the name of a directory on this machine."""
    plain = str(work)
    names = {plain, plain.replace("\\", "/"), plain.replace("\\", "\\\\")}
    needles = [name.encode() for name in names]
    for path in program.rglob("*"):
        if path.is_file():
            content = path.read_bytes()
            if any(needle in content for needle in needles):
                name = path.relative_to(program)
                raise SystemExit(f"{name} contains the name of the build directory.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.partition("\n")[0])
    parser.add_argument("--nsis", type=Path, required=True, help="makensis.exe")
    parser.add_argument("--out", type=Path, default=ROOT / "dist")
    args = parser.parse_args()
    output = args.out.absolute()
    output.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(dir=output, prefix=".build-") as directory:
        work = Path(directory)
        program = work / "program"

        stage(program, work)
        compile_modules(program)
        build_launcher(program, work)
        shutil.copy(ROOT / "LICENSE", program / "LICENSE")
        (program / MARKER).touch()

        check_payload(program)
        refuse_build_paths(program, work)

        size = sum(path.stat().st_size for path in program.rglob("*") if path.is_file())
        run(
            *(args.nsis.absolute(), "-V2", "-WX"),
            f"-DVERSION={application_version()}",
            f"-DPROGRAM={program}",
            f"-DMARKER={MARKER}",
            f"-DLICENSE={ROOT / 'LICENSE'}",
            f"-DSIZE={size // 1024}",
            f"-DOUTPUT={output / INSTALLER}",
            WINDOWS / "installer.nsi",
        )
    print(output / INSTALLER)


if __name__ == "__main__":
    main()
