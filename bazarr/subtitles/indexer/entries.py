# coding=utf-8
"""One entry of a media row's stored ``subtitles`` list.

The column holds the repr of a Python list and every reader parses it with
``ast.literal_eval``. An external file is ``[language, path, size]``. An
embedded track is ``[language, None, None, codec]``: no path, no size, and the
subtitle format knowit reported for the stream, lowercased, or None when knowit
could not name it. Rows indexed before the codec was stored still hold the
three element ``[language, None, None]`` until the media is indexed again.

Readers index an entry by position behind a length check and never unpack it
into a fixed number of names. That is what keeps a trailing field harmless.
"""


def normalize_codec(value):
    """The codec as stored: knowit's format string lowercased, or None."""
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    return value or None


def normalize_stream_index(value):
    """A non-negative 0-based subtitle stream index, or None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return int(text)
    return None


def embedded_entry(language, codec, title=None, stream_index=None):
    """The stored entry for an in-container track.

    Slot 4 is the track title (or None when untitled and a stream index follows).
    Slot 5 is the 0-based subtitle stream index in the container (matching
    ffmpeg's ``0:s:N``). When ``stream_index`` is absent, entries preserve their
    existing four- or five-element shape.
    """
    entry = [language, None, None, normalize_codec(codec)]
    value = str(title).strip() if title else ""
    index = normalize_stream_index(stream_index)
    if index is not None:
        entry.append(value or None)
        entry.append(index)
    elif value:
        entry.append(value)
    return entry


def entry_codec(entry):
    """The codec an embedded entry carries, or None.

    None for an external file, for an entry indexed before the codec was
    stored, and for a track knowit could not name.
    """
    if not isinstance(entry, (list, tuple)) or len(entry) < 4 or entry[1]:
        return None
    return normalize_codec(entry[3])


def entry_predates_codecs(entry):
    """Whether an embedded entry was stored before codecs were.

    True for the three element ``[language, None, None]`` an old index left,
    which a new scan replaces with a four element entry. False for an entry
    that carries the codec field even when it holds None: knowit could not name
    that track, and scanning again does not change it. False for an external
    file, whose third field is its size.
    """
    return isinstance(entry, (list, tuple)) and len(entry) == 3 and not entry[1]


def entry_title(entry):
    """The embedded track's own title, or None for an external or older entry."""
    if not isinstance(entry, (list, tuple)) or len(entry) < 5 or entry[1]:
        return None
    value = entry[4]
    return str(value).strip() or None if value else None


def entry_stream_index(entry):
    """The embedded track's 0-based subtitle stream index, or None."""
    if not isinstance(entry, (list, tuple)) or len(entry) < 6 or entry[1]:
        return None
    return normalize_stream_index(entry[5])
