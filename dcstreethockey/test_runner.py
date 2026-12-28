"""Test runner that keeps the test suite off the internet.

Some pages fetch a forecast from the National Weather Service when nothing is
cached. A test that renders one of those pages without mocking the fetch used
to call the real service, so whether it did depended on which test had filled
the cache first, and the suite needed the internet to stay quiet. Every
`requests` call now fails with ConnectionError during tests, the same way a
dead network would. Code that fetches from the internet already handles that,
and a test that needs a response mocks `requests.get` as before.
"""

from unittest.mock import patch

import requests
from django.test.runner import DiscoverRunner


def _refuse(*args, **kwargs):
    raise requests.exceptions.ConnectionError(
        "Tests must not use the network. Mock the request instead."
    )


class NoNetworkTestRunner(DiscoverRunner):
    def setup_test_environment(self, **kwargs):
        super().setup_test_environment(**kwargs)
        self._network_block = patch(
            "requests.adapters.HTTPAdapter.send", side_effect=_refuse
        )
        self._network_block.start()

    def teardown_test_environment(self, **kwargs):
        self._network_block.stop()
        super().teardown_test_environment(**kwargs)
