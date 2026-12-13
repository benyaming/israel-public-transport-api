import pytest

from israel_transport_api import keys as cli


def test_days_must_be_positive():
    parser = cli.build_parser()
    for bad in ('0', '-3', 'x'):
        with pytest.raises(SystemExit):
            parser.parse_args(['stats', '--days', bad])
    assert parser.parse_args(['stats', '--days', '1']).days == 1
