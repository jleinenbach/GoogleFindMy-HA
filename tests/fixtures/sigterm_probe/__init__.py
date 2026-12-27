# tests/fixtures/sigterm_probe/__init__.py
"""A test that waits with a child process, to be stopped with SIGTERM.

``tests/test_conftest_sigterm.py`` runs ``waiting_cases.py`` in a child pytest
process, so the real ``tests/conftest.py`` loads there.  Never collected by the
normal run: pytest only collects ``test_*.py`` and ``*_test.py``.
"""
