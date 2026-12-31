import importlib.util
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch


def load_test_base():
    package = types.ModuleType('tap_tester')
    package.__path__ = []
    modules = {'tap_tester': package}
    for name in ('connections', 'menagerie', 'runner'):
        module = types.ModuleType('tap_tester.' + name)
        setattr(package, name, module)
        modules[module.__name__] = module
    spec = importlib.util.spec_from_file_location(
        'activecampaign_test_base', Path(__file__).resolve().parents[1] / 'base.py')
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, modules):
        spec.loader.exec_module(module)
    return module.ActiveCampaignTest


class TestTapTesterDiscoveryExpectations(unittest.TestCase):
    def setUp(self):
        self.tap_test = load_test_base()()
        self.expected = self.tap_test.expected_check_streams()

    def test_access_dependent_streams_may_be_present_or_missing(self):
        self.tap_test.verify_discovered_streams(self.expected)
        self.tap_test.verify_discovered_streams(
            self.expected - self.tap_test.ACCESS_DEPENDENT_STREAMS)

    def test_other_missing_streams_fail(self):
        with self.assertRaises(AssertionError):
            self.tap_test.verify_discovered_streams(self.expected - {'contacts'})

    def test_unexpected_streams_fail(self):
        with self.assertRaises(AssertionError):
            self.tap_test.verify_discovered_streams(self.expected | {'unexpected_stream'})
