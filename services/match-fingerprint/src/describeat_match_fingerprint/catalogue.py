"""The catalogue file: which titles the app knows about, and their ids.

The index that the fingerprinter writes to is keyed by whatever string
the reference audio was filed under. The app, though, speaks in two
different identifiers and they are not the same thing:

* ``song_name`` is the **titleId** — a UUID — and it is the one the app
  looks the title up by.
* ``song_id`` is an **integer** the app barely uses.

So the service needs a mapping from the index's key to the title's real
identifiers, and the operator has to supply it. It is a small JSON file,
and it is the one piece of the deployment that cannot be derived from
the audio.

The format is::

    {
      "titles": {
        "oppenheimer": {
          "title_id": "2b237778-288a-4b05-b075-798804d26537",
          "song_id": 42,
          "name": "Oppenheimer"
        }
      }
    }

This module reads that file and writes it back. The write is atomic, for
the same reason the index write is: the matcher reads it while it may be
being changed, and a truncated JSON file would stop the service
answering at all.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path


class CatalogueError(Exception):
    """Something wrong with the catalogue file."""


@dataclass(frozen=True)
class CatalogueEntry:
    """One title, as the app needs to hear about it."""

    #: The key the index knows this title by.
    key: str
    #: The titleId UUID, which the app looks the title up by.
    title_id: str
    #: The integer id, which the app barely uses.
    song_id: int
    #: The title's name, for logging and for the operator's benefit.
    name: str = ""


class Catalogue:
    """The titles the matcher knows about."""

    def __init__(self, entries: dict[str, CatalogueEntry] | None = None) -> None:
        self._entries: dict[str, CatalogueEntry] = dict(entries or {})

    def __len__(self) -> int:
        return len(self._entries)

    def __contains__(self, key: str) -> bool:
        return key in self._entries

    def keys(self) -> list[str]:
        return list(self._entries)

    def get(self, key: str) -> CatalogueEntry | None:
        return self._entries.get(key)

    def entry_for(self, key: str) -> CatalogueEntry:
        """The entry for a key, falling back to the key itself."""
        found = self._entries.get(key)
        if found is not None:
            return found
        return CatalogueEntry(key=key, title_id=key, song_id=0, name=key)

    @classmethod
    def load(cls, path: Path | str) -> "Catalogue":
        """Read a catalogue file."""
        path = Path(path)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise CatalogueError(f"The catalogue file {path} does not exist.") from exc
        except json.JSONDecodeError as exc:
            raise CatalogueError(f"The catalogue file {path} is not valid JSON: {exc}") from exc

        titles = payload.get("titles", payload)
        if not isinstance(titles, dict):
            raise CatalogueError(
                f"The catalogue file {path} should hold an object of titles."
            )

        entries: dict[str, CatalogueEntry] = {}
        for key, value in titles.items():
            if not isinstance(value, dict):
                raise CatalogueError(f"The entry for {key!r} is not an object.")
            entries[key] = CatalogueEntry(
                key=key,
                title_id=str(value.get("title_id", value.get("titleId", key))),
                song_id=int(value.get("song_id", value.get("songId", 0))),
                name=str(value.get("name", "")),
            )
        return cls(entries)

    @classmethod
    def empty(cls) -> "Catalogue":
        return cls()

    def as_payload(self) -> dict[str, object]:
        """The file's shape, for writing back."""
        return {
            "titles": {
                key: {
                    "title_id": entry.title_id,
                    "song_id": entry.song_id,
                    "name": entry.name,
                }
                for key, entry in self._entries.items()
            }
        }

    def with_title(
        self,
        key: str,
        *,
        title_id: str,
        song_id: int = 0,
        name: str = "",
    ) -> Catalogue:
        """A copy of this catalogue with one title added or replaced."""
        entries = dict(self._entries)
        entries[key] = CatalogueEntry(
            key=key, title_id=title_id, song_id=song_id, name=name or key
        )
        return Catalogue(entries)

    def without_title(self, key: str) -> Catalogue:
        """A copy of this catalogue with one title taken out.

        A title that is not there is simply not taken out, so this can
        be called without checking first.
        """
        entries = dict(self._entries)
        entries.pop(key, None)
        return Catalogue(entries)

    def save(self, path: Path | str) -> Path:
        """Write the catalogue file, atomically."""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f"{path.name}.tmp-{os.getpid()}")

        try:
            temporary.write_text(
                json.dumps(self.as_payload(), indent=2) + "\n", encoding="utf-8"
            )
            os.replace(temporary, path)
        finally:
            try:
                temporary.unlink()
            except OSError:
                pass
        return path
