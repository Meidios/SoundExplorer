import hashlib
import struct

import numpy as np
import pytest
import soundfile as sf

from scripts.check_region import check_region, main
from scripts.prepare_audio_check import write_fixture
from soundexplorer_core.regions import export_audio_region


@pytest.fixture
def transfer(tmp_path):
    source = tmp_path / "侧环绕 [5.1] #_5-9_3.wav"
    output = tmp_path / f"{source.stem}_523-95900_12.wav"
    write_fixture(source, 48000, 6, 0x60F, 2)
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    export_audio_region(source, output, 523, 95900)
    return source, output, digest


def test_check_numbered_delivery_is_read_only(transfer, capsys):
    source, output, digest = transfer
    files = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in source.parent.iterdir()}
    assert main([str(source), str(output), "--source-sha256", digest.upper()]) == 0
    report = capsys.readouterr().out
    assert "PASS " in report and "[523, 95900), 95377 frames, 572262 samples" in report
    assert "48000 Hz, 6 channels, PCM_24, mask=0x60F, BWF=172800523, iXML=identical" in report
    assert "SHA256=verified" in report
    assert {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in source.parent.iterdir()} == files


@pytest.mark.parametrize(
    "tag,offset,message",
    [
        (b"fmt ", 20, "channel layout"),
        (b"bext", 338, "BWF"),
        (b"iXML", 18, "iXML"),
        (b"data", (70000 * 6 + 4) * 3, "source frame 70523, output frame 70000, channel 5"),
    ],
)
def test_check_reports_corruption_and_nonzero_exit(transfer, capsys, tag, offset, message):
    source, output, _ = transfer
    raw = bytearray(output.read_bytes())
    raw[raw.index(tag) + 8 + offset] ^= 1
    output.write_bytes(raw)
    assert main([str(source), str(output)]) == 1
    result = capsys.readouterr()
    assert "FAIL " in result.err and message in result.err and not result.out
    assert output.read_bytes() == raw


def test_check_rejects_wrong_source_digest_bounds_and_truncation(transfer):
    source, output, _ = transfer
    with pytest.raises(ValueError, match="SHA256"):
        check_region(source, output, "0" * 64)
    with pytest.raises(ValueError, match="source stem"):
        check_region(source, output.with_name("unrelated_523-95900.wav"))
    wrong = output.with_name(f"{source.stem}_523-95901.wav")
    wrong.write_bytes(output.read_bytes())
    with pytest.raises(ValueError, match="frame range"):
        check_region(source, wrong)
    output.write_bytes(output.read_bytes()[:-300])
    with pytest.raises(ValueError, match="frame range"):
        check_region(source, output)


def test_check_detects_low_bit_of_full_precision_pcm_without_optional_chunks(tmp_path):
    source = tmp_path / "discrete.wav"
    output = tmp_path / "discrete_19-20.wav"
    sf.write(source, np.full(40, 2**30, dtype=np.int32), 96000, subtype="PCM_32")
    export_audio_region(source, output, 19, 20)
    assert "mask=absent, BWF=absent, iXML=absent" in check_region(source, output)
    with output.open("r+b") as stream:
        stream.seek(-4, 2)
        stream.write(struct.pack("<i", 2**30 + 1))
    with pytest.raises(ValueError, match="output frame 0, channel 1"):
        check_region(source, output)
