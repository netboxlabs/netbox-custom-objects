#!/usr/bin/env python3
"""Verify a built wheel ships the runtime data NetBox needs and nothing it shouldn't.

Usage: verify_wheel_contents.py <wheel-or-installed-directory>

The wheel's contents come entirely from the ``package-data`` glob in pyproject.toml, so
a packaging change can silently drop the templates (leaving a plugin that installs fine
and then 500s on every view) or sweep in artefacts from a dirty working tree. Both
failure modes are caught here, before anything is published.

Passing a directory instead of a wheel applies the same checks to the package tree under
it, which is how the install smoke test holds a ``pip install``ed copy to the same rules
without keeping a second list of expected files. That install must use ``--no-compile``,
since byte-compiling the package would trip the no-bytecode check below.
"""

import sys
import zipfile
from pathlib import Path, PurePosixPath

PACKAGE = 'netbox_custom_objects'

# Runtime-critical files. Templates are loaded by path at render time and migrations by
# name, so neither is exercised by an import check — they have to be verified as data.
REQUIRED_FILES = {
    f'{PACKAGE}/__init__.py',
    f'{PACKAGE}/models.py',
    f'{PACKAGE}/utilities.py',
    f'{PACKAGE}/migrations/0001_initial.py',
    f'{PACKAGE}/templates/{PACKAGE}/customobject.html',
    # The portable schema format's JSON Schema, loaded at runtime by the schema validator.
    f'{PACKAGE}/schema/cot_schema_v1.json',
    # In-app model documentation, built by zensical before packaging rather than tracked
    # in git, so a build that skips that step would otherwise ship without it.
    f'{PACKAGE}/static/docs/models/{PACKAGE}/customobjecttype/index.html',
}
REQUIRED_PREFIXES = (
    f'{PACKAGE}/api/',
    f'{PACKAGE}/forms/',
    f'{PACKAGE}/graphql/',
    f'{PACKAGE}/management/',
    f'{PACKAGE}/migrations/',
    f'{PACKAGE}/related_tabs/',
    f'{PACKAGE}/schema/',
    f'{PACKAGE}/templates/buttons/',
    f'{PACKAGE}/templates/{PACKAGE}/',
    f'{PACKAGE}/templates/{PACKAGE}/htmx/',
    f'{PACKAGE}/templates/{PACKAGE}/inc/',
    f'{PACKAGE}/templates/{PACKAGE}/related_tabs/',
    f'{PACKAGE}/templatetags/',
)

# Never ship these. The test suite is excluded in [tool.setuptools.packages.find] and needs a full
# NetBox checkout to run; compiled bytecode and editable-install leftovers only appear
# when a build is run over a dirty tree.
FORBIDDEN_PREFIXES = (f'{PACKAGE}/tests/',)
FORBIDDEN_SEGMENTS = (
    '__pycache__',
    '.pytest_cache',
    '.ruff_cache',
)
FORBIDDEN_SEGMENT_SUFFIXES = ('.egg-info',)


def members(target):
    """Return the package-relative file list of a wheel, or of an installed package tree."""
    path = Path(target)
    if path.is_dir():
        # Scoped to the package so that the rest of site-packages is not swept in.
        return [str(p.relative_to(path).as_posix()) for p in (path / PACKAGE).rglob('*') if p.is_file()]
    with zipfile.ZipFile(path) as archive:
        return [name for name in archive.namelist() if not name.endswith('/')]


def main(argv):
    if len(argv) != 2:
        print('usage: verify_wheel_contents.py <wheel-or-installed-directory>')
        return 2
    names = members(argv[1])
    errors = []

    errors += [f'missing required file: {name}' for name in sorted(REQUIRED_FILES) if name not in names]
    errors += [
        f'no files found under required prefix: {prefix}'
        for prefix in REQUIRED_PREFIXES
        if not any(name.startswith(prefix) for name in names)
    ]

    for name in sorted(names):
        if name.startswith(FORBIDDEN_PREFIXES):
            errors.append(f'unexpected file: {name}')
        elif any(
            segment in FORBIDDEN_SEGMENTS or segment.endswith(FORBIDDEN_SEGMENT_SUFFIXES)
            for segment in PurePosixPath(name).parts
        ):
            errors.append(f'unexpected build artefact: {name}')
        elif name.endswith(('.pyc', '.pyo')):
            errors.append(f'unexpected compiled bytecode: {name}')

    if errors:
        print(f'{argv[1]} failed verification:')
        for error in errors:
            print(f'  - {error}')
        return 1

    print(f'OK: {argv[1]} contains {len(names)} package files and passes all checks')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
