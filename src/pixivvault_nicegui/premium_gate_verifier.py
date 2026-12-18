"""Salted activation verifier only. No password or reversible password material."""
def load_verifier(settings):
    salt = settings.hex_bytes('premium_salt_hex', min_length=16, max_length=64)
    verifier = settings.hex_bytes('premium_verifier_hex', min_length=32, max_length=32)
    iterations = settings.integer('premium_iterations', minimum=100_000, maximum=2_000_000, default=600_000)
    if salt is None or verifier is None or iterations is None:
        return None
    return salt, verifier, iterations
