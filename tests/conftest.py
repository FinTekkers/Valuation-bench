"""Shared pytest options. `--venv` lives here because pytest reads options only from the root
conftest; tests/sandbox/conftest.py turns it into the `venv` parameter."""


def pytest_addoption(parser):
    parser.addoption("--venv", action="append", default=[], metavar="PATH",
                     help="a sandbox venv to run tests/sandbox against (repeatable; "
                          "default: $VB_SANDBOX_VENVS, colon-separated, else the default sandbox)")
