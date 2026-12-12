"""The catalogue: which titles the matcher knows about, and their ids.

The index that the training service builds is keyed by whatever string
the reference audio was filed under. The app, though, speaks in two
different identifiers and they are not the same thing:

* ``song_name`` is the **titleId** — a UUID — and it is the one the app
  looks the title up by (``hooks/useStore.ts`` does
  ``titles.find(t => t.titleId === match.song_name)``).
* ``song_id`` is an **integer** the app barely uses.

So the service needs a mapping from the index's key to the title's real
identifiers, and the operator has to supply it. It is a small JSON file,
and it is the one piece of the deployment that cannot be derived from the
audio.

The file looks like this::

    {
      "titles": {
        "oppenheimer": {
          "title_id": "2b237778-288a-4b05-b075-798804d26537",
          "song_id": 42,
          "name": "Oppenheimer"
        }
      }
    }

The keys are the index's title ids. A title that is in the index but not
in this file is still matchable, but it is answered with the index key
as the title id, which the app will not find. The service says so when
it starts, because a missing title is a silent failure otherwise.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path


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
        """The entry for a key, falling back to the key itself.

        A title that is in the index but not in the catalogue file is
        still matchable. It is answered with the index key as the title
        id, which the app will not resolve, so the service reports
        these at startup rather than letting them fail silently.
        """
        found = self._entries.get(key)
        if found is not None:
            return found
        return CatalogueEntry(key=key, title_id=key, song_id=0, name=key)

    def missing_from_catalogue(self, index_keys: list[str]) -> list[str]:
        """The index keys that the catalogue file does not describe."""
        return [key for key in index_keys if key not in self._entries]

    @classmethod
    def load(cls, path: Path | str) -> "Catalogue":
        """Read a catalogue file."""
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        titles = payload.get("titles", payload)

        entries: dict[str, CatalogueEntry] = {}
        for key, value in titles.items():
            if not isinstance(value, dict):
                raise ValueError(f"The entry for {key!r} is not an object.")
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
