"""Run python build_cloud.py from a VS 2022 x64 developer shell (MSVC 14.44)."""
import hashlib
from pathlib import Path
import shutil
import subprocess
import tempfile
from urllib.request import urlopen

HEADERS = {
    "bambu_networking.hpp": (
        "https://raw.githubusercontent.com/bambulab/BambuStudio/v02.07.01.62/src/slic3r/Utils/bambu_networking.hpp",
        "a611f95dd93306437a47ffae8f48c33558c22f07623b12b3b569a56ef1313efd"),
    "json.hpp": (
        "https://raw.githubusercontent.com/nlohmann/json/v3.11.3/single_include/nlohmann/json.hpp",
        "9bea4c8066ef4a1c206b2be5a36302f8926f7fdc6087af5d20b417d0cf103ea6"),
}


def build():
    here = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory(prefix="bambu-build-") as tmp:
        work = Path(tmp)
        for name, (url, expected) in HEADERS.items():
            with urlopen(url, timeout=30) as stream:
                header = stream.read()
            if hashlib.sha256(header).hexdigest() != expected:
                raise ValueError("Header checksum mismatch: " + name)
            (work / name).write_bytes(header)
        shutil.copyfile(here / "bambu_cloud.cpp", work / "bambu_cloud.cpp")
        subprocess.run(["cl.exe", "/nologo", "/utf-8", "/std:c++17", "/MD", "/EHsc", "/bigobj",
                        "/D_WIN32_WINNT=0x0A00", "/DNDEBUG", "/Febambu_cloud.exe", "bambu_cloud.cpp",
                        "/link", "kernel32.lib", "/incremental:no"], cwd=work, check=True,
                       creationflags=subprocess.CREATE_NO_WINDOW)
        shutil.copy2(work / "bambu_cloud.exe", here / "bambu_cloud.exe")


if __name__ == "__main__":
    build()
