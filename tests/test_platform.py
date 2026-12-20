"""Check per-OS browser-profile placement without launching a browser."""
import unittest
from pathlib import Path
from unittest.mock import patch

import browser_login


class MacPlatformTests(unittest.TestCase):
    def test_macos_profile_stays_outside_source_tree(self):
        home = Path('/Users/example')
        with patch.object(browser_login.sys, 'platform', 'darwin'), \
             patch.object(browser_login.Path, 'home', return_value=home):
            self.assertEqual(
                browser_login.profile_dir(),
                home / 'Library' / 'Application Support' / 'TalkCloudRecovery' / 'browser_profile',
            )

    def test_linux_uses_xdg_data_location(self):
        with patch.object(browser_login.sys, 'platform', 'linux'), \
             patch.dict(browser_login.os.environ, {'XDG_DATA_HOME': '/tmp/private-data'}):
            self.assertEqual(
                browser_login.profile_dir(),
                Path('/tmp/private-data/TalkCloudRecovery/browser_profile'),
            )


if __name__ == '__main__':
    unittest.main()
