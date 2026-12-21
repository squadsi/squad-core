"""Squad operator tools package (tenant_trace, sq).

This file is REQUIRED — do not delete. Without an ``__init__.py`` this
directory is only an implicit-namespace portion (PEP 420); a third-party
distribution that ships a top-level ``tools`` package (pulled transitively by
e.g. the langchain stack) is a REGULAR package, so CPython's import machinery
returns IT and ``import tools.tenant_trace`` fails with
``ModuleNotFoundError: No module named 'tools.tenant_trace'`` — which froze the
CI ``Unit Tests`` job and, since ``deploy needs: ci``, the whole deploy
pipeline (2026-08-04). Making this a real package (found first via pytest's
``pythonpath = ["."]``) resolves the shadowing deterministically.
"""
