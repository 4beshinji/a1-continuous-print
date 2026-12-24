"""Validate folder exports without transport or physical hardware."""

import zipfile

import pytest

from a1print import archive


@pytest.mark.parametrize('contents', [b'', b'incomplete ZIP'])
def test_incomplete_export_is_rejected(tmp_path, contents):
    source = tmp_path / 'export.3mf'
    source.write_bytes(contents)
    with pytest.raises(ValueError):
        archive.check_archive(source)


def test_model_project_without_sliced_plates_is_rejected(tmp_path):
    source = tmp_path / 'model.3mf'
    with zipfile.ZipFile(source, 'w') as output:
        output.writestr('3D/3dmodel.model', '<model/>')
    with pytest.raises(ValueError, match='already sliced'):
        archive.check_archive(source)


def test_corrupted_plate_checksum_is_rejected(tmp_path):
    source = tmp_path / 'export.3mf'
    with zipfile.ZipFile(source, 'w') as output:
        output.writestr('Metadata/plate_1.gcode', 'G1 X123 Y456\n')
    archive.check_archive(source)
    source.write_bytes(source.read_bytes().replace(b'G1 X123', b'G1 X999'))
    with pytest.raises(ValueError, match='checksum'):
        archive.check_archive(source)


def test_compressed_export_must_fit_expanded_size_limit(tmp_path, monkeypatch):
    source = tmp_path / 'export.3mf'
    with zipfile.ZipFile(source, 'w', compression=zipfile.ZIP_DEFLATED) as output:
        output.writestr('Metadata/plate_1.gcode', 'G1 X1\n' * 100)
    monkeypatch.setattr(archive, 'MAX_EXPANDED', 100)
    with pytest.raises(ValueError, match='validation limits'):
        archive.check_archive(source)
