import sys
from pathlib import Path

if not __package__:
    # Started by path (start at login runs `python .../pingme/__main__.py app --hidden`
    # from any folder): make the package importable instead of its own folder.
    sys.path[0] = str(Path(__file__).resolve().parent.parent)

from pingme.cli import main  # noqa: E402

sys.exit(main())
