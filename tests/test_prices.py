"""The prices and USDC contracts this server charges.

A change to either number changes what a caller pays. The missing-tool check is
the control: a price table that answered every name would still pass the first
assertion's keys if someone later appended a default.
"""

import unittest

import config


class Prices(unittest.TestCase):
    def test_each_tool_has_one_published_price(self):
        self.assertEqual(
            config.PRICES,
            {
                "image_gen": "$0.10",
                "chat": "$0.002",
                "scrape": "$0.03",
                "seo_audit": "$0.05",
                "content_gen": "$0.01",
            },
        )

    def test_usdc_addresses_are_the_circle_contracts(self):
        self.assertEqual(
            config.USDC_ADDRESSES["base-sepolia"],
            "0x036CbD53842c5426634e7929541eC2318f3dCF7e",
        )
        self.assertEqual(
            config.USDC_ADDRESSES["base"],
            "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
        )

    def test_an_unlisted_tool_has_no_price(self):
        self.assertNotIn("web_search", config.PRICES)


if __name__ == "__main__":
    unittest.main()
