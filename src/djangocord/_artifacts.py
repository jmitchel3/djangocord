"""Small, atomic, private JSON artifacts shared across runner integrations."""

import os
import warnings
from pathlib import Path
from tempfile import NamedTemporaryFile

from ._native import History


def write_report(path, contents):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as new:
        try:
            new.write(contents)
            new.write("\n")
            new.close()
            os.replace(new.name, path)
        finally:
            Path(new.name).unlink(missing_ok=True)


def load_history(path, runner):
    if not path:
        return None
    try:
        return History(runner, Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return History(runner)
    except (ValueError, OSError) as exc:
        warnings.warn(
            f"Keeping discovery order. Cannot use {path}: {exc}", RuntimeWarning, stacklevel=2
        )
        # Preserve malformed or unrelated files for inspection.
        return None


def save_history(path, history, observations):
    if history is not None and observations:
        try:
            write_report(path, history.update(observations))
        except OSError as exc:
            warnings.warn(f"Cannot save DjangoCord history: {exc}", RuntimeWarning, stacklevel=2)
