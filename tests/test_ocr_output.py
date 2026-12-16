from types import SimpleNamespace
from unittest.mock import patch

import pytest
from PIL import Image

import app


@pytest.mark.parametrize('private', [True, False])
@pytest.mark.parametrize('tsv', [True, False])
def test_ocr_output_without_named_configs(tmp_path, private, tsv):
    device = SimpleNamespace(ocr=str(tmp_path / 'tesseract.exe'), manual_window=None)
    image = Image.new('L', (20, 20))
    result = SimpleNamespace(returncode=0, stdout=b'' if private else '')
    with patch.object(app, 'DATA', tmp_path), patch('app.subprocess.run', return_value=result) as run:
        if private:
            app.Device.recognize_private(device, image, tsv=tsv)
            assert not list(tmp_path.iterdir())
        else:
            app.Device.recognize(device, image, 'sample', tsv=tsv)
    args = run.call_args.args[0]
    assert 'tsv' not in args
    assert ('tessedit_create_tsv=1' in args) == tsv
    if tsv:
        assert args[-2:] == ['-c', 'tessedit_create_tsv=1']
