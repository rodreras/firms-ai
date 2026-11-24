import unittest

from firms_ai.config import FirmsConfig
from firms_ai.schemas import DEFAULT_MAX_DAYS


class TestFirmsConfig(unittest.TestCase):
    def test_defaults_and_environment_overrides(self):
        self.assertEqual(FirmsConfig.from_env({}), FirmsConfig())
        self.assertEqual(FirmsConfig().max_days, DEFAULT_MAX_DAYS)
        self.assertEqual(FirmsConfig().catalog_ttl_seconds, 300)
        self.assertEqual(
            FirmsConfig.from_env({"FIRMS_MAX_DAYS": "30", "FIRMS_CATALOG_TTL_SECONDS": "0.5"}),
            FirmsConfig(max_days=30, catalog_ttl_seconds=0.5),
        )
        self.assertEqual(FirmsConfig.from_env({"FIRMS_CATALOG_TTL_SECONDS": "0"}).catalog_ttl_seconds, 0)

    def test_rejects_invalid_environment_values(self):
        for name, value in (
            ("FIRMS_MAX_DAYS", "0"), ("FIRMS_MAX_DAYS", "1.5"),
            ("FIRMS_CATALOG_TTL_SECONDS", "-1"), ("FIRMS_CATALOG_TTL_SECONDS", "nan"),
            ("FIRMS_CATALOG_TTL_SECONDS", "inf"), ("FIRMS_CATALOG_TTL_SECONDS", ""),
        ):
            with self.subTest(name=name, value=value), self.assertRaisesRegex(ValueError, name):
                FirmsConfig.from_env({name: value})

    def test_direct_configuration_validates_limits(self):
        with self.assertRaisesRegex(ValueError, "FIRMS_MAX_DAYS"):
            FirmsConfig(max_days=True)
        with self.assertRaisesRegex(ValueError, "FIRMS_CATALOG_TTL_SECONDS"):
            FirmsConfig(catalog_ttl_seconds=-1)
