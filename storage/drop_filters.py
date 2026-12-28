"""Shared Drop search predicates for the SQLite and MySQL timelines."""

_MEDIA = {
    "image": "jpg jpeg png webp gif bmp tiff tif heic heif avif svg",
    "video": "mp4 mkv webm avi mov m4v wmv flv mpg mpeg 3gp",
    "audio": "mp3 m4a flac wav ogg oga opus aac wma aiff",
}
_FILES = {
    "document": "pdf doc docx xls xlsx ppt pptx odt ods odp csv rtf txt md epub pages numbers key",
    "archive": "zip rar 7z tar gz tgz bz2 xz zst lz4",
    "code": "py js ts jsx tsx vue html htm css scss json yaml yml xml sh bash bat ps1 go rs java php rb c h cpp hpp cs sql toml ini swift kt lua",
    "installer": "apk apks xapk aab ipa exe msi dmg pkg deb rpm appimage",
}
DROP_CATEGORIES = {"", "link", "text", "file", "other", *_MEDIA, *_FILES}


def _extensions(extensions: str) -> str:
    # Only the fixed lists above enter SQL. SUBSTR with a negative offset
    # works on both engines and also matches names containing several dots.
    return " OR ".join(
        f"SUBSTR(LOWER(filename), -{len(ext) + 1}) = '.{ext}'"
        for ext in extensions.split()
    )


_MEDIA_KIND = (
    "CASE "
    + " ".join(
        f"WHEN INSTR(LOWER(mime), '{kind}/') = 1 THEN '{kind}'"
        for kind in _MEDIA
    )
    + " "
    + " ".join(
        f"WHEN {_extensions(extensions)} THEN '{kind}'"
        for kind, extensions in _MEDIA.items()
    )
    + " ELSE 'file' END"
)


def drop_filters(query: str, category: str, pinned_only: bool, placeholder: str) -> tuple[list[str], list]:
    clauses = []
    params = []
    if query:
        clauses.append(
            f"(INSTR(LOWER(text), LOWER({placeholder})) > 0 OR "
            f"INSTR(LOWER(filename), LOWER({placeholder})) > 0)"
        )
        params.extend((query, query))
    if pinned_only:
        clauses.append("pinned_at IS NOT NULL")
    if category in ("text", "link"):
        clauses.append("kind = 'text'")
        link = "(INSTR(LOWER(text), 'https://') > 0 OR INSTR(LOWER(text), 'http://') > 0)"
        clauses.append(link if category == "link" else "NOT " + link)
    elif category:
        clauses.extend(("kind = 'file'", f"{_MEDIA_KIND} = {placeholder}"))
        params.append(category if category in _MEDIA else "file")
        if category in _FILES:
            clauses.append(f"({_extensions(_FILES[category])})")
        elif category == "other":
            clauses.append(f"NOT ({_extensions(' '.join(_FILES.values()))})")
    return clauses, params
