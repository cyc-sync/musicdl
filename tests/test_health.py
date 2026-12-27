from pathlib import Path
import json
import os
import shutil
import wave

import numpy as np
import pytest

from musicdl_tool import health
from musicdl_tool.lossless_check import check_lossless
from musicdl_tool.tags import read_tags, write_tags


def wav(path, source=None, rate=44100):
    if source is None:
        source = np.zeros(rate * 2, dtype="<i2")
    with wave.open(str(path), "wb") as out:
        out.setparams((1, 2, rate, 0, "NONE", ""))
        out.writeframes(source.astype("<i2").tobytes())
    return path


def noise(seed=1):
    # Nonmusical test signal with changing spectral energy.
    rng = np.random.default_rng(seed)
    chunks = []
    for _ in range(36):
        signal = rng.normal(0, 1200, 22050)
        spec = np.fft.rfft(signal)
        spec[rng.integers(80, 1700):] *= 0.015
        chunks.append(np.fft.irfft(spec))
    return np.concatenate(chunks)


@pytest.fixture
def library(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    def run(action="scan", **kwargs):
        return health.execute(root, dict(action=action, **kwargs), data_dir=tmp_path / "data")
    return root, run


def test_quick_albums_and_versions(library):
    root, run = library
    for i, track in enumerate(["1/4", "3/4", "3/4"]):
        path = wav(root / f"{i}.wav")
        write_tags(path, dict(album="Test", artist="Artist", title="Signal", tracknumber=track))
    (root / "bad.flac").write_bytes(b"invalid")
    result = run()
    items = result["report"]["findings"]
    assert result["report"]["summary"]["count"] == 4
    album = next(x for x in items if x["kind"] == "album")
    assert "2、4" in album["detail"] and "重复曲序 3" in album["detail"]
    assert any(x["kind"] == "version" for x in items)
    assert any("缺年份" in x["detail"] for x in items)
    assert any(x["kind"] == "file" and x["files"] == ["bad.flac"] for x in items)
    assert run("report", id=result["reports"][0]["id"])["report"] == result["report"]


def test_deep_hash_fp_health_and_cache(library):
    root, run = library
    signal = noise()
    a = wav(root / "a.wav", signal)
    shutil.copy2(a, root / "b.wav")
    os.link(a, root / "link.wav")
    wav(root / "changed.wav", signal * 0.65)
    wav(root / "different.wav", noise(5))
    wav(root / "silent.wav")
    (root / "bad.flac").write_bytes(b"corrupt")
    before = {p.name: health.digest(p) for p in root.iterdir()}
    result = run(deep=True)["report"]
    assert result["summary"]["redundant"] == a.stat().st_size
    assert result["summary"]["total"] == sum(p.stat().st_size for p in root.iterdir())
    fp = [x for x in result["findings"] if x["title"] == "音频指纹相近"]
    assert len(fp) == 1 and set(fp[0]["files"]) == {"a.wav", "changed.wav"}
    assert any(x["title"] == "解码失败" for x in result["findings"])
    assert any(x["files"] == ["silent.wav"] and x["title"] == "证据不足" for x in result["findings"])
    assert run(deep=True)["report"]["summary"]["cached"] == 6
    assert run(deep=True, force=True)["report"]["summary"]["cached"] == 0
    assert before == {p.name: health.digest(p) for p in root.iterdir()}


def test_cutoff_evidence(tmp_path):
    raw = np.random.default_rng(4).normal(0, 3000, 44100 * 18)
    spec = np.fft.rfft(raw)
    spec[np.fft.rfftfreq(len(raw), 1/44100) > 16000] = 0
    # Float32 PCM avoids a 16-bit quantization noise floor above the test cutoff.
    import av
    dest = tmp_path / "filtered.wav"
    with av.open(str(dest), "w") as out:
        stream = out.add_stream("pcm_f32le", rate=44100)
        stream.layout = "mono"
        frame = av.AudioFrame.from_ndarray((np.fft.irfft(spec) / 32768).astype("f")[None, :], format="flt", layout="mono")
        frame.sample_rate = 44100
        for packet in stream.encode(frame):
            out.mux(packet)
        for packet in stream.encode(None):
            out.mux(packet)
    info = check_lossless(dest, window_s=5)
    assert info["verdict"] in {"suspicious_cutoff", "fake_lossy_transcode"}
    assert info["confidence"] == "high"
    assert info["windows"] == 3
    assert check_lossless(wav(tmp_path / "silent.wav"))["verdict"] == "unknown"


def test_edit_and_verified_rollback(library):
    root, run = library
    path = wav(root / "test.wav")
    original = path.read_bytes()
    first = run("inspect", file=path.name)
    edit = run("edit", file=path.name, stamp=first["stamp"], updates={"artist": "A", "title": "Test"})
    assert read_tags(path)["artist"] == "A"
    stored = path.read_bytes()
    with pytest.raises(ValueError):
        run("edit", file=path.name, stamp=first["stamp"], updates={"title": "stale"})
    change = edit["changes"][0]
    assert change["committed"]
    undo = run("undo", id=change["id"])
    assert path.read_bytes() == original
    redo = next(x for x in undo["changes"] if x["undo"])
    run("undo", id=redo["id"])
    assert path.read_bytes() == stored
    path.write_bytes(b"external modification")
    with pytest.raises(ValueError):
        run("undo", id=change["id"])
    assert path.read_bytes() == b"external modification"


def test_paths_and_retention(library):
    root, run = library
    path = wav(root / "a.wav")
    outside = wav(root.parent / "outside.wav")
    (root / "link.wav").symlink_to(outside)
    for file in ["../outside.wav", str(outside), "link.wav"]:
        with pytest.raises(ValueError):
            run("inspect", file=file)
    for _ in range(11):
        run()
    assert len(run("list")["reports"]) == 10
    path.unlink()
    with pytest.raises(RuntimeError):
        run()
    assert len(run("list")["reports"]) == 10


def test_flac_album_totals_and_backup_integrity(library):
    import av
    from mutagen.flac import FLAC
    root, run = library
    path = root / "album.flac"
    with av.open(str(path), "w") as output:
        stream = output.add_stream("flac", rate=44100)
        stream.layout = "mono"
        frame = av.AudioFrame.from_ndarray(np.zeros((1, 88200), dtype="<i2"), format="s16", layout="mono")
        frame.sample_rate = 44100
        for packet in stream.encode(frame):
            output.mux(packet)
        for packet in stream.encode(None):
            output.mux(packet)
    tags = FLAC(path)
    tags.update(album="test", artist="one", tracknumber="1", tracktotal="3")
    tags.save()
    assert read_tags(path)["tracknumber"] == "1/3"
    first = run("inspect", file=path.name)
    result = run("edit", file=path.name, stamp=first["stamp"], updates={"tracknumber": "2/4"})
    change = result["changes"][0]
    assert change["diff"]["tracknumber"] == ["1/3", "2/4"]
    assert FLAC(path)["tracktotal"] == ["4"]
    assert any("1、3、4" in item["detail"] for item in run()["report"]["findings"])
    before = path.read_bytes()
    backup = next((root.parent / "data/health").rglob("*.bak"))
    backup.write_bytes(b"damaged backup")
    with pytest.raises(ValueError, match="备份不完整"):
        run("undo", id=change["id"])
    assert path.read_bytes() == before


def test_cancellation_preserves_report(library):
    root, run = library
    wav(root / "one.wav")
    first = run()["reports"]
    def cancel(*args):
        raise InterruptedError()
    with pytest.raises(InterruptedError):
        health.execute(root, {"action": "scan", "deep": True}, progress=cancel, data_dir=root.parent / "data")
    assert run("list")["reports"] == first
