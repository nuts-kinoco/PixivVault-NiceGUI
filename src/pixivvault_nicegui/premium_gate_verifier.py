"""Salted activation verifier only. No password or reversible password material."""
ITERATIONS = 600000
SALT = bytes.fromhex('00')
VERIFIER = bytes.fromhex('00')
