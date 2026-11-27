"""Tests run on the small spaCy model (D32), whatever .env says for production, so CI never
downloads the large one. `make postcall-test-large` runs them on production's model
(POSTCALL_TEST_MODEL=en_core_web_lg)."""

import os

os.environ["PRESIDIO_SPACY_MODEL"] = os.environ.get("POSTCALL_TEST_MODEL", "en_core_web_sm")
