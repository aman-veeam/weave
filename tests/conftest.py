import os
import tempfile

# Must happen before any weave import: config reads WEAVE_HOME once.
os.environ["WEAVE_HOME"] = tempfile.mkdtemp(prefix="weave-test-")
os.environ["WEAVE_KEYS"] = tempfile.mkdtemp(prefix="weave-test-keys-")
os.environ["WEAVE_RAG"] = "0"  # no real models in WEAVE tests; tests/rag inject their own WeaveKnowledge

import pytest  # noqa: E402

from weave import demo  # noqa: E402
from weave.cell import cells  # noqa: E402


@pytest.fixture(scope="session")
def rw_repos():
    """Fresh clones of the cells' RW-AMER-PROD-TEST repos (needs network to github.com), once per session."""
    demo.init(force=True)


@pytest.fixture(scope="session")
def cell(rw_repos):
    return cells.get("auth-service")


@pytest.fixture(scope="session")
def pipeline_cell(rw_repos):
    return cells.get("data-pipeline")
