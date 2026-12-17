"""Stable content digest for indexed definitions."""

import hashlib
import json


def definition_digest(entry):
    encoded = json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode()).hexdigest()
