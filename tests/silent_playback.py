"""Explicit opt-in CoreAudio integration smoke test, isolated from the real library."""
from contextlib import closing
from pathlib import Path
import subprocess
import tempfile
import wave
from musicdl_tool.library_db import LibraryIndex


def main():
    root = Path(__file__).resolve().parents[1]
    sources = root / "native_app/Sources/MusicDLNative"
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        with closing(LibraryIndex(work, work / "data/library.db")) as db:
            for name in ["a.wav", "b.wav"]:
                path = work / name
                with wave.open(str(path), "wb") as wav:
                    wav.setparams((2, 2, 44100, 0, "NONE", ""))
                    wav.writeframes(bytes(2 * 44100 * 4))
                db.upsert_track(path)
        binary = work / "silent-check"
        subprocess.run(["swiftc", "-parse-as-library", "-module-cache-path", str(root / "native_app/.build/check-cache"),
                        *(str(sources / f"{name}.swift") for name in
                          ["Models", "CoreAudioHAL", "DSPProcessor", "AudioEngine", "LibraryStore"]),
                        str(root / "tests/SilentPlayback.swift"), "-lsqlite3", "-o", str(binary)], check=True)
        subprocess.run([binary, work], cwd=work, check=True, timeout=20)


if __name__ == "__main__":
    main()
