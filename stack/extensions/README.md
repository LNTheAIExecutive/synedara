# stack/extensions

Synedara's own Hindsight extensions, loaded through Hindsight's supported extension points and
mounted read-only into the engine at `/opt/hindsight-ext` (`PYTHONPATH`).

- `bank_allowlist.py` — operation validator: only the configured banks can be created or written;
  reads and deletes stay open; every write operation of the pinned release is classified, unknown
  ones are refused. Tested by `ops/tests/test_bank_allowlist.py`.
