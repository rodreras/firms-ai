import unittest
from unittest.mock import MagicMock, patch

import main


class TestLauncherExtensions(unittest.TestCase):
    def test_installs_only_missing_extensions(self):
        for missing in ([], [("httpfs",)], [("httpfs",), ("spatial",)]):
            with self.subTest(missing=missing):
                connection = MagicMock()
                connection.execute.return_value.fetchall.return_value = missing
                with patch.object(main.duckdb, "connect") as connect:
                    connect.return_value.__enter__.return_value = connection
                    main._install_missing_extensions()
                self.assertEqual(
                    [call.args[0] for call in connection.install_extension.call_args_list],
                    [name for name, in missing],
                )
