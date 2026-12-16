"""Exact, one-way compatibility for pre-redaction minute evidence.

An existing receipt and the complete set of reviewed reader hashes must both
match. A new plan, a new output, and every other reader use live hashes.
Only provenance is translated. The original inputs, rows and signatures
are still recomputed and checked by their respective readers.
"""

from .infra.hashing import fingerprint


# SHA-256 of current reader set -> frozen receipts, original changed module hashes.
_REPLAYS = {
    # snapshot
    "c45e6771eba74a2efd51cb1dc1a3754643b50c8b6833b9ed8f47418a61e02dd9": (
        frozenset((
            "3394af2ac6822817882d5f2080e59e992fb0a15c752bb36aa80d3aaefc100514",
            "35aca393e0f7bd1120ed6395ce0e5fb910309944251321f0b6efc0d55bd7ef2b",
            "40099c4f29280b6430ccdc65afbdffc2819dc358826d0f80d7459db6540789a0",
            "b79c1b5c933f0b76bccfaef0c5c43b74d5bca25fc7353b0809dc6c62e5a11d4c",
            "d00ee7cfe58700afa58af9367c05332e15b72ee0a1fb5d8801efc64773bc347c",
            "d65e22d8ad7ff2d38ca18672ec0ed5aa9615a09d8c4b4dda79a8f71a54d18b49",
            "da3374379294cff2dd053082e91574ddf52e2b13ecf346f73670ed85297479fb",
        )),
        {
            "minute_snapshot_review_run.py": "fdbed728347efb833ad8cf12a69d56568875de0f347dcb3f5949c58c7bdf3aaa",
            "minute_snapshot_review_store.py": "3de0c0748f5fab51f5f149299ba93fac9ef67968c1fd92ad7b5864c1d519b7f8",
        },
    ),
    # day
    "d31f37f8ada30a5c6f1781ab5371876b77e00b82baf71262329e6d95e5785e75": (
        frozenset((
            "b79c1b5c933f0b76bccfaef0c5c43b74d5bca25fc7353b0809dc6c62e5a11d4c",
        )),
        {
            "minute_day_review.py": "95999e390701a857c6eda82cda6526436ec16fc2b5f33abf9cb7d529a440819e",
            "minute_day_review_checks.py": "7d623b485ec0b9a1eac3c3a0c6d109f893192bfb2bad60377f17515374793bc8",
        },
    ),
    # boundary
    "3c541efcba9c99fc3ba3feda73775ab60e5f6a7564b2bda625ec5f0da12e0f1c": (
        frozenset((
            "0483bc4f3fbde90df329d919236ea8b4b8e6d1ebbbe21a4932f2d7da98a42e36",
            "291a6b60433e53d31c90a812308ea2096e7eaa0623391e3288a96e1044b6ddf6",
            "62ada1ce162889e7a637560c5d42b71c40f1cf9c7707cb0240e0a9512b408d3a",
            "9e073f7eae1d970dd9e8fb0e8b2c41afca2fb4b753ee1581e1953d2c40c9449f",
        )),
        {
            "minute_boundary_followup.py": "ebaa5d173429544cc9e5af01a071278b69ffea82ff8227b9d7a5ac40b106d20b",
            "minute_boundary_followup_run.py": "fef368723f2aba5c73b40920de448da99c1ddb327d3c07bc1618c0c060e1c60c",
        },
    ),
    # units
    "0c5911e93cce2441ddf866ef2788e3f9d2746a6d2430ff8aa0d11b0d39e788bd": (
        frozenset((
            "031c2f81ec2713d3d21bd2066a7248636920f39a28e901c75eeeb9ed29ca9ae4",
            "6250e998b9a7fe861708b67fb432b7aad856b7443d6bd8ad7e1e6f034c07a965",
            "bb274f9e127906c0041747a0ed25d9e4ee031106016b6830197e202f975f1784",
        )),
        {
            "minute_unit_review.py": "ac1ee0e83ce44bdc377dc0a80c0460e5fa6ba86e743e90d5d348748f04631797",
            "minute_unit_review_sources.py": "51e0065f4953d86b56eb1af01c9e22cd4c7fe14bd0d44886ec6201e591d8ead9",
        },
    ),
}


def for_receipt(current, digest):
    if digest is None:
        return current
    pair = _REPLAYS.get(fingerprint(current))
    if pair is None or digest not in pair[0]:
        return current
    return current | pair[1]
