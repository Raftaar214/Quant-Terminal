"""Builds dist\\OptionAlarm.exe (one file, no Python needed on the PC that runs it).

    python build_exe.py

Python 3.14 ships Tcl/Tk 9 with its script library inside two zip files, which PyInstaller 6.21 does not find, so they
are unpacked here and bundled as _tcl_data / _tk_data (where PyInstaller's tkinter start-up hook looks for them).
"""
import glob
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORK = HERE / "build"
TCL_ROOT = Path(sys.base_prefix) / "tcl"


def unpack(pattern: str, inner: str, target: Path) -> bool:
    found = sorted(glob.glob(str(TCL_ROOT / pattern)))
    if not found:
        return False
    if target.exists():
        shutil.rmtree(target)
    with zipfile.ZipFile(found[-1]) as z:
        for name in z.namelist():
            if name.startswith(inner + "/") and not name.endswith("/"):
                out = target / name[len(inner) + 1:]
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(z.read(name))
    return True


def main():
    WORK.mkdir(exist_ok=True)
    extra = ["--add-data", f"{HERE / 'replay_test_days.csv'};."]
    tcl, tk = WORK / "tcltk" / "_tcl_data", WORK / "tcltk" / "_tk_data"
    if unpack("libtcl*.zip", "tcl_library", tcl) and unpack("libtk*.zip", "tk_library", tk):
        extra += ["--add-data", f"{tcl};_tcl_data", "--add-data", f"{tk};_tk_data"]
    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--onefile", "--windowed", "--name", "OptionAlarm",
           "--distpath", str(HERE / "dist"), "--workpath", str(WORK), "--specpath", str(WORK), *extra, str(HERE / "option_alarm.py")]
    subprocess.run(cmd, check=True, cwd=HERE)
    print("built", HERE / "dist" / "OptionAlarm.exe")


if __name__ == "__main__":
    main()
