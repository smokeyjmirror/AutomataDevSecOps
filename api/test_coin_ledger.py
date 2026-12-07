import unittest

from coin_ledger import MINERS, hash_block


class CoinLedgerTests(unittest.TestCase):
    def test_exactly_twelve_simulated_miners_are_configured(self):
        self.assertEqual(len(MINERS), 12)
        self.assertEqual(len({miner['name'] for miner in MINERS}), 12)

    def test_block_hash_is_deterministic_and_covers_block_contents(self):
        block = {
            'height': 1,
            'previous_hash': 'a' * 64,
            'miner_id': 1,
            'transactions': [{'id': 5, 'amount': '2.0000'}],
        }

        original_hash = hash_block(block)

        self.assertEqual(hash_block(block), original_hash)
        self.assertNotEqual(
            hash_block({**block, 'transactions': [{'id': 5, 'amount': '3.0000'}]}),
            original_hash,
        )


if __name__ == '__main__':
    unittest.main()
