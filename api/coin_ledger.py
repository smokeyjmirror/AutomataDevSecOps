import hashlib
import json


MINERS = [
    {'id': miner_id, 'name': f'Orivane Sim Agent {miner_id:02d}', 'status': 'simulated'}
    for miner_id in range(1, 13)
]


def hash_block(block):
    encoded = json.dumps(
        block, sort_keys=True, separators=(',', ':'), ensure_ascii=True
    ).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()
